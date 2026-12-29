"""Stateful DAG scheduler with checkpointing, bounded retries and recovery."""
import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from probatum.kernel.lease import check_lease
from probatum.kernel.provenance import PRODUCER, Witness
from probatum.observability.tracing import span
from probatum.observability.metrics import metrics
from probatum.kernel.task_budget import current_budget, budget_node_context
from probatum.kernel.model_budget import estimate_model_budget
from probatum.capabilities.base import NodeHalt, Run, TaskStoreView
from probatum.kernel.prompt_context import TaskPromptContextCache
from probatum.compiler.spec import compile_spec
from probatum.contracts import IntentContract
from probatum.contracts.outcome import Outcome
from probatum.kernel.llm import Model, ModelError, ModelRouter
from probatum.kernel.model_selection import assign_model_tiers
from probatum.kernel.state import IllegalTransition
from probatum.kernel.store import Store
from probatum.kernel.tasks import carry, task_from
from probatum.orchestration.plan import MAX_ATTEMPTS, build_plan, validate_plan
from probatum.kernel.task_families import classify_task
from probatum.orchestration.registry import CAPS
from probatum.orchestration.coordination import coordinate_wave
from probatum.orchestration.workflow_intelligence import resolve_workflow_intelligence, select_execution_batch
from probatum.orchestration.recovery_graph import dependency_recovery_plan
from probatum.kernel.task_families import TASK_FAMILIES
from probatum.kernel.recovery import classify_failure
from probatum.reviews.service import ReviewManager


TERMINAL_NODE_STATES = {"SUCCEEDED", "FAILED_FINAL", "SKIPPED", "CANCELLED"}
WAITING_NODE_STATES = {"WAITING_FOR_INPUT", "WAITING_FOR_APPROVAL"}


class Orchestrator:
    def __init__(self, store: Store, model: Model, planner_enabled: bool | None = None,
                 budget_options: dict | None = None, fast_model: Model | None = None):
        self.store, self.model = store, model
        self.fast_model = fast_model
        self.planner_enabled = (os.environ.get("PROBATUM_ENABLE_LLM_PLANNER", "0") == "1"
                                if planner_enabled is None else bool(planner_enabled))
        self.budget_options = dict(budget_options or {})
        # Reuse only the compact confirmed task brief. Source text is intentionally
        # not cached here so revocations and context-packet changes take effect
        # immediately on the next capability invocation.
        self.prompt_context_cache = TaskPromptContextCache()

    def _budget_forecast(self, rec: dict, plan: dict) -> dict:
        return estimate_model_budget(
            rec.get("spec") or {}, plan,
            sources=self.store.sources(rec["task_id"], with_text=False),
            store=self.store, task_id=rec["task_id"], options=self.budget_options,
            model_capabilities={cap_id: cap.requires_model for cap_id, cap in CAPS.items()})

    def _apply_saved_budget_forecast(self, rec: dict) -> dict:
        """Apply a persisted forecast on first execution and every durable resume."""
        plan = rec.get("plan")
        if not isinstance(plan, dict) or not plan.get("nodes"):
            return rec
        if not isinstance(plan.get("model_budget_forecast"), dict):
            plan = copy.deepcopy(plan)
            plan["model_budget_forecast"] = self._budget_forecast(rec, plan)
            rec = self._save(rec, rec["state"], "task model usage budget estimated", plan=plan)
        budget = current_budget()
        if budget and budget.task_id == rec.get("task_id"):
            budget.apply_forecast(plan["model_budget_forecast"])
        return rec

    def _save(self, rec: dict, state: str, reason: str, **changes) -> dict:
        self.store.save(rec["task_id"], rec["version"], state, carry(rec, **changes), reason)
        return self.store.get(rec["task_id"])

    def _advance(self, rec: dict, to: str, reason: str, **changes) -> dict:
        task = task_from(rec)
        task.move(to, reason)
        return self._save(rec, task.state, reason, **changes)

    def _plan_for_task(self, rec: dict) -> dict:
        skill = rec.get("skill") or None
        spec = rec.get("spec") or {}
        strict = spec.get("assurance_profile_recommendation") == "STRICT"
        if skill:
            manifest = skill.get("manifest")
            if not manifest or manifest.get("approval_status") != "APPROVED":
                raise ValueError("task skill snapshot is not approved")
            if int(manifest.get("version", -1)) != int(skill.get("version", -2)):
                raise ValueError("task skill version does not match its immutable snapshot")
            plan = build_plan(spec, manifest, "STRICT" if strict else manifest.get("assurance_profile"))
        else:
            plan = build_plan(spec, assurance_profile="STRICT" if strict else None,
                              planner_model=self.model if self.planner_enabled else None)

        family = TASK_FAMILIES.get(str(plan.get("task_family", "")))
        assurance_floor = family.default_assurance_profile if family else plan.get("assurance_profile", "STANDARD")
        context_sufficiency = (rec.get("manifest") or {}).get("context_sufficiency", {})
        intelligence = resolve_workflow_intelligence(spec, plan, context_sufficiency, assurance_floor)
        plan["assurance_profile"] = intelligence["assurance"]["effective_profile"]
        plan["max_parallel_nodes"] = intelligence["execution"]["max_parallel_nodes"]
        plan["workflow_intelligence"] = intelligence
        source_rows = self.store.sources(rec["task_id"], with_text=False)
        source_chars = sum(max(0, int(row.get("chars") or 0)) for row in source_rows)
        assign_model_tiers(plan, spec, fast_available=self.fast_model is not None,
                           source_count=len(source_rows), source_chars=source_chars)
        plan["model_budget_forecast"] = self._budget_forecast(rec, plan)
        budget = current_budget()
        if budget and budget.task_id == rec.get("task_id"):
            budget.apply_forecast(plan["model_budget_forecast"])
        return plan

    def _node_key(self, rec: dict, plan: dict, node: dict) -> str:
        refs = []
        for artifact in self.store.artifacts(rec["task_id"]):
            if artifact["node_id"] in node.get("depends_on", []):
                refs.append(artifact["sha256"])
        raw = "|".join([rec["task_id"], plan["plan_id"], str(plan["plan_version"]), node["id"], *sorted(refs)])
        return hashlib.sha256(raw.encode()).hexdigest()

    def _record_node_event(self, rec: dict, node: dict, event: str, **payload) -> None:
        self.store.append_event(rec["task_id"], event, "CAPABILITY", node["capability_id"],
                                {"node_id": node["id"], "attempt": node.get("attempts", 0), **payload})

    def _finalize_failed(self, rec: dict, plan: dict, reason: str) -> dict:
        required_failed = [n for n in plan["nodes"] if n.get("required", True) and n["status"] in ("FAILED_FINAL", "SKIPPED", "CANCELLED")]
        deliverable = any(a["kind"] == "report" for a in self.store.artifacts(rec["task_id"]))
        outcome = Outcome.PARTIAL.value if deliverable else Outcome.FAILED.value
        failure = {
            "schema_version": "1.0", "status": "FAILED", "reason": reason,
            "failed_nodes": [{"node_id": n["id"], "capability_id": n["capability_id"], "error": n.get("error")} for n in required_failed],
            "recovery": "Resume is not automatic because at least one required node cannot continue. Correct the issue and create a new task or explicitly retry after remediation.",
        }
        self._persist_artifact(rec["task_id"], "execution_failure", "execution_failure", json.dumps(failure))
        rec = self._save(rec, "RUNNING", reason, plan=plan, outcome=outcome, execution_failure=failure)
        return self._advance(rec, "FINALIZED", f"failed: {reason}")

    def _resolve_stalled_plan(self, rec: dict, plan: dict) -> tuple[dict, str]:
        """Resolve dependency dead-ends and ensure no task is stranded RUNNING."""
        changed = False
        by_id = {str(n["id"]): n for n in plan["nodes"]}
        # Any node whose prerequisite can no longer succeed is explicitly skipped.
        for node in plan["nodes"]:
            if node["status"] not in ("PENDING", "READY", "FAILED_RETRYABLE"):
                continue
            deps = [by_id[str(d)] for d in node.get("depends_on", [])]
            if any(d["status"] in ("FAILED_FINAL", "SKIPPED", "CANCELLED") for d in deps):
                node.update(status="SKIPPED", error="dependency cannot succeed")
                changed = True
        if changed:
            rec = self._save(rec, rec["state"], "unrunnable dependants skipped", plan=plan)
        waiting = [n for n in plan["nodes"] if n["status"] in WAITING_NODE_STATES]
        runnable = [n for n in plan["nodes"] if n["status"] in ("PENDING", "READY", "FAILED_RETRYABLE")
                    and all(by_id[str(d)]["status"] == "SUCCEEDED" for d in n.get("depends_on", []))]
        required_failures = [n for n in plan["nodes"] if n.get("required", True) and n["status"] in ("FAILED_FINAL", "SKIPPED", "CANCELLED")]
        if required_failures:
            return self._finalize_failed(rec, plan, "required execution node failed or became unreachable"), "FINALIZED"
        if waiting:
            target = "WAITING_FOR_APPROVAL" if any(n["status"] == "WAITING_FOR_APPROVAL" for n in waiting) else "WAITING_FOR_USER"
            if rec["state"] != target:
                rec = self._advance(rec, target, "execution is waiting for user action", plan=plan)
            return rec, target
        if runnable:
            return rec, "CONTINUE"
        required_complete = all(n["status"] == "SUCCEEDED" for n in plan["nodes"] if n.get("required", True))
        all_terminal = all(n["status"] in TERMINAL_NODE_STATES for n in plan["nodes"])
        if required_complete and all_terminal:
            if rec["state"] == "RUNNING":
                rec = self._advance(rec, "ASSEMBLED", "all required plan nodes reached terminal success")
            return rec, "ASSEMBLED"
        return self._finalize_failed(rec, plan, "no runnable node or valid wait condition remains"), "FINALIZED"

    def _pause_for_intervention(self, rec: dict, plan: dict) -> dict | None:
        """Honor a user pause only between fully committed DAG waves."""
        owner_id = rec.get("owner_id", "local-user")
        control = self.store.task_control(rec["task_id"], owner_id)
        if not control.get("pause_requested"):
            return None
        if any(n.get("status") == "RUNNING" for n in plan.get("nodes", [])):
            return None
        review = ReviewManager(self.store, owner_id).request_execution_intervention(rec, control)
        paused = self._advance(rec, "WAITING_FOR_REVIEW", "user intervention requested at a safe execution boundary",
                               execution_review_id=review["id"], execution_review_snapshot_sha256=review["snapshot_sha256"])
        self.store.clear_task_pause(rec["task_id"], owner_id)
        self.store.append_event(rec["task_id"], "EXECUTION_PAUSED_FOR_REVIEW", "SYSTEM", "orchestrator",
                                {"review_id": review["id"], "snapshot_sha256": review["snapshot_sha256"],
                                 "completed_nodes": review["snapshot"].get("completed_nodes", []),
                                 "pending_nodes": review["snapshot"].get("pending_nodes", [])})
        return paused

    def _recover_interrupted(self, rec: dict) -> dict:
        """Close any wave left open by a process exit and make its unfinished nodes retryable.

        A process can die after node results are committed but before the wave summary is
        written. In that case all nodes may already be terminal; the wave is still recorded
        as interrupted because the process did not commit its completion boundary.
        """
        plan = copy.deepcopy(rec["plan"])
        cut = [n for n in plan["nodes"] if n["status"] == "RUNNING"]
        active = plan.pop("active_execution_wave", None)
        if not cut and not active:
            return rec
        for node in cut:
            limit = min(MAX_ATTEMPTS, CAPS[node["capability_id"]].max_attempts)
            node.update(status="FAILED_FINAL" if node["attempts"] >= limit else "FAILED_RETRYABLE",
                        error="interrupted before it finished")
        now = datetime.now(timezone.utc).isoformat()
        recovery = {
            "schema_version": "1.0",
            "wave_id": (active or {}).get("wave_id", "unknown"),
            "status": "INTERRUPTED_RECOVERED",
            "started_at": (active or {}).get("started_at"),
            "recovered_at": now,
            "node_ids": list((active or {}).get("node_ids", [n["id"] for n in cut])),
            "node_results": [{"node_id": n["id"], "status": n["status"],
                              "attempts": n.get("attempts", 0), "artifact_id": n.get("artifact_id"),
                              "error_class": "Interrupted" if n in cut else None}
                             for n in plan["nodes"] if n["id"] in set((active or {}).get("node_ids", [x["id"] for x in cut]))],
            "limitation": "The worker exited before committing the wave completion record; node-level artifacts and statuses remain authoritative.",
        }
        plan["last_execution_wave"] = recovery
        rec = self._save(rec, "RUNNING", "interrupted execution wave recovered", plan=plan)
        wave_no = int((active or {}).get("sequence", plan.get("execution_wave_count", 0)))
        artifact_id = self._persist_artifact(rec["task_id"], f"execution_wave_recovery_{wave_no:03d}",
                                              "execution_wave", json.dumps(recovery, sort_keys=True))
        self.store.append_event(rec["task_id"], "EXECUTION_WAVE_RECOVERED", "SYSTEM", "orchestrator",
                                {"wave_id": recovery["wave_id"], "artifact_id": artifact_id,
                                 "interrupted_nodes": [n["id"] for n in cut]})
        return self.store.get(rec["task_id"])

    def _persist_artifact(self, task_id: str, node_id: str, kind: str, content: str, **kwargs):
        from probatum.kernel.task_budget import current_budget, budget_node_context
        budget = current_budget()
        if budget: budget.consume("storage_bytes", len(content.encode("utf-8")))
        with span("artifact.persist", task_id=task_id, node_id=str(node_id), capability_id=str(kwargs.get("producer_capability_id", "system"))):
            return self.store.add_artifact(task_id, node_id, kind, content, **kwargs)

    def _parallel_eligible(self, node: dict) -> bool:
        cap = CAPS[node["capability_id"]]
        if not cap.supports_parallel or cap.side_effect_level != "NONE":
            return False
        if cap.requires_model and not bool(getattr(self.model, "supports_concurrent_requests", False)):
            return False
        return True

    def _execute_capability(self, rec: dict, task_id: str, node: dict) -> tuple[str, dict]:
        cap = CAPS[node["capability_id"]]
        with span("capability.execute", task_id=task_id, node_id=str(node.get("id", "")), capability_id=str(node.get("capability_id", ""))), budget_node_context(str(node.get("id", ""))):
            return self._execute_capability_inner(rec, task_id, node, cap)

    def _execute_capability_inner(self, rec: dict, task_id: str, node: dict, cap) -> tuple[str, dict]:
        selected_model = self.model
        if self.fast_model is not None and str(node.get("model_tier", "STANDARD")).upper() == "FAST":
            # FAST is attempted only for explicitly annotated low-risk nodes. A
            # retryable FAST-provider failure may fall back to the standard model.
            selected_model = ModelRouter(self.fast_model, self.model,
                                         role=f"capability:{node.get('capability_id', 'unknown')}")
        shared_context = self.prompt_context_cache.get(rec)
        run = Run(rec, TaskStoreView(self.store, task_id), Witness(selected_model, self.store, task_id, PRODUCER),
                  node["id"], shared_context)
        for artifact_kind in cap.required_input_artifact_kinds:
            run.input(artifact_kind)
        kind, content = cap.fn(run)
        if not isinstance(kind, str) or not isinstance(content, dict):
            raise TypeError("capability must return (artifact_kind: str, content: dict)")
        if cap.output_artifact_kinds and kind not in cap.output_artifact_kinds:
            raise TypeError(f"capability {node['capability_id']} returned undeclared artifact kind {kind!r}")
        return kind, content

    def _execute_ready_batch(self, rec: dict, plan: dict, batch: list[dict], task_id: str) -> tuple[dict, str]:
        """Mark a dependency wave running once, execute safe nodes concurrently, then commit results serially.

        Serial commits avoid stale task-version writes. A process crash leaves every in-flight
        node RUNNING in the persisted DAG, allowing the normal restart recovery path to fence
        and retry those nodes from their deterministic idempotency keys.
        """
        check_lease()
        budget = current_budget()
        if budget:
            budget.consume("node_count", len(batch))
            budget.observe_max("parallelism", min(len(batch), int(plan.get("max_parallel_nodes", 1))))
        sequence = int(plan.get("execution_wave_count", 0)) + 1
        wave_id = f"wave_{sequence:04d}"
        started_at = datetime.now(timezone.utc).isoformat()
        for node in batch:
            node.update(status="RUNNING", attempts=node.get("attempts", 0) + 1, error=None,
                        idempotency_key=self._node_key(rec, plan, node))
        plan["execution_wave_count"] = sequence
        plan["active_execution_wave"] = {"wave_id": wave_id, "sequence": sequence,
                                         "started_at": started_at, "node_ids": [n["id"] for n in batch]}
        rec = self._save(rec, "RUNNING", "execution wave started", plan=plan)
        self.store.append_event(task_id, "EXECUTION_WAVE_STARTED", "SYSTEM", "orchestrator",
                                {"wave_id": wave_id, "sequence": sequence,
                                 "node_ids": [n["id"] for n in batch],
                                 "parallelism": min(len(batch), int(plan.get("max_parallel_nodes", 1)))})
        for node in batch:
            self._record_node_event(rec, node, "NODE_STARTED", idempotency_key=node["idempotency_key"],
                                    execution_wave=wave_id)

        results: dict[str, tuple[str, dict] | BaseException] = {}
        if len(batch) > 1:
            workers = min(len(batch), int(plan.get("max_parallel_nodes", 1)))
            with ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="probatum-cap") as pool:
                # Context variables carry task/tenant budget identity into worker
                # threads so parallel model calls are metered against the same task.
                futures = {node["id"]: pool.submit(copy_context().run, self._execute_capability,
                                                    rec, task_id, node) for node in batch}
                # Resolve in plan order for deterministic commit ordering and reports.
                for node in batch:
                    try:
                        results[node["id"]] = futures[node["id"]].result()
                    except BaseException as exc:
                        results[node["id"]] = exc
        else:
            node = batch[0]
            try:
                results[node["id"]] = self._execute_capability(rec, task_id, node)
            except BaseException as exc:
                results[node["id"]] = exc

        check_lease()  # before committing anything this wave produced
        pause_for_retry = False
        permanent_failure = False
        for node in batch:
            result = results[node["id"]]
            if not isinstance(result, BaseException):
                kind, content = result
                all_artifacts = self.store.artifacts(task_id, latest_only=False)
                by_id = {str(n["id"]): n for n in plan.get("nodes", [])}
                ancestors: set[str] = set()
                pending = list(node.get("depends_on", []))
                while pending:
                    parent = str(pending.pop())
                    if parent in ancestors:
                        continue
                    ancestors.add(parent)
                    pending.extend(by_id.get(parent, {}).get("depends_on", []))
                input_ids = [a["artifact_id"] for a in all_artifacts if a["node_id"] in ancestors]
                source_refs = [s["source_id"] for s in self.store.sources(task_id, with_text=False)]
                artifact_id = self._persist_artifact(task_id, node["id"], kind,
                    json.dumps(content, sort_keys=True), producer_capability_id=node["capability_id"],
                    producer_capability_version=node["capability_version"],
                    input_artifact_ids=input_ids, source_refs=source_refs)
                node.update(status="SUCCEEDED", artifact_id=artifact_id, error=None)
                rec = self._save(self.store.get(task_id), "RUNNING", f"{node['id']} succeeded", plan=plan)
                self._record_node_event(rec, node, "NODE_SUCCEEDED", artifact_id=artifact_id)
                continue

            exc = result
            if not isinstance(exc, Exception):
                # Preserve process-interruption semantics for BaseException subclasses.
                raise exc
            cap = CAPS[node["capability_id"]]
            max_attempts = min(MAX_ATTEMPTS, cap.max_attempts)
            decision = classify_failure(exc, node.get("attempts", 1), max_attempts)
            history = list(node.get("recovery_history", []))
            history.append(decision)
            retryable = decision["action"] == "RETRY_BOUNDED"
            node.update(
                status="FAILED_RETRYABLE" if retryable else "FAILED_FINAL",
                error=decision["safe_error_summary"],
                failure_category=decision["category"],
                recovery_action=decision["action"],
                recovery_history=history[-10:],
            )
            dependency_recovery = dependency_recovery_plan(plan, node["id"], decision)
            node["dependency_recovery"] = dependency_recovery
            recovery_rows = list(plan.get("dependency_recovery_history", []))
            recovery_rows.append({"node_id": node["id"], **dependency_recovery})
            plan["dependency_recovery_history"] = recovery_rows[-50:]
            if retryable:
                pause_for_retry = True
            else:
                permanent_failure = True
            rec = self._save(self.store.get(task_id), "RUNNING", f"{node['id']} failed: {decision['category']}", plan=plan)
            self._record_node_event(rec, node,
                                    "NODE_FAILED_RETRYABLE" if retryable else "NODE_FAILED_FINAL",
                                    recovery_decision=decision)

        rec = self.store.get(task_id)
        node_results = [{"node_id": node["id"], "capability_id": node["capability_id"],
                         "status": node.get("status"), "attempts": node.get("attempts", 0),
                         "artifact_id": node.get("artifact_id"),
                         "error_class": (type(results[node["id"]]).__name__
                                         if isinstance(results[node["id"]], BaseException) else None),
                         "failure_category": node.get("failure_category"),
                         "recovery_action": node.get("recovery_action"),
                         "last_recovery_decision": (node.get("recovery_history") or [None])[-1]}
                        for node in batch]
        # Node attempts are persisted as immutable, typed records independently
        # of the mutable plan snapshot and wave summary.
        full_artifacts = {str(a["artifact_id"]): a for a in self.store.artifacts(task_id, latest_only=False)}
        by_id = {str(n["id"]): n for n in plan.get("nodes", [])}
        source_refs_all = [s["source_id"] for s in self.store.sources(task_id, with_text=False)]
        for node in batch:
            pending = list(node.get("depends_on", [])); ancestors: set[str] = set()
            while pending:
                parent = str(pending.pop())
                if parent in ancestors:
                    continue
                ancestors.add(parent)
                pending.extend(by_id.get(parent, {}).get("depends_on", []))
            input_ids = [a["artifact_id"] for a in full_artifacts.values() if a["node_id"] in ancestors]
            artifact = full_artifacts.get(str(node.get("artifact_id"))) if node.get("artifact_id") is not None else None
            error_value = results[node["id"]]
            error_data = None
            if isinstance(error_value, BaseException):
                error_data = {"error_type": type(error_value).__name__,
                              "summary": str(node.get("error") or "execution failed")[:500],
                              "category": node.get("failure_category")}
            self.store.record_node_result(task_id, {
                "node_id": node["id"], "capability_id": node["capability_id"],
                "capability_version": node["capability_version"],
                "status": node.get("status") if node.get("status") in {"SUCCEEDED", "FAILED_RETRYABLE", "FAILED_FINAL", "NEEDS_INPUT", "BLOCKED"} else "FAILED_FINAL",
                "attempt_count": max(1, int(node.get("attempts", 1))),
                "input_artifact_ids": input_ids, "output_artifact_id": node.get("artifact_id"),
                "output_sha256": artifact.get("sha256") if artifact else None,
                "error": error_data, "started_at": started_at,
                "finished_at": datetime.now(timezone.utc).isoformat(),
            })
        wave_status = ("FAILED" if any(n["status"] == "FAILED_FINAL" for n in node_results)
                       else "RETRY_PENDING" if any(n["status"] == "FAILED_RETRYABLE" for n in node_results)
                       else "SUCCEEDED" if all(n["status"] == "SUCCEEDED" for n in node_results)
                       else "INCOMPLETE")
        coordination = coordinate_wave(batch, results, wave_id)
        coordination_artifact_id = self._persist_artifact(
            task_id, f"coordination_{wave_id}", "wave_coordination",
            json.dumps(coordination, sort_keys=True))
        self.store.append_event(task_id, "EXECUTION_WAVE_COORDINATED", "SYSTEM", "wave_coordinator",
                                {"wave_id": wave_id, "artifact_id": coordination_artifact_id,
                                 "status": coordination["status"], "summary": coordination["summary"]})
        summary = {"schema_version": "1.0", "wave_id": wave_id, "sequence": sequence,
                   "status": wave_status, "started_at": started_at,
                   "completed_at": datetime.now(timezone.utc).isoformat(),
                   "node_ids": [n["id"] for n in batch], "node_results": node_results,
                   "parallelism": min(len(batch), int(plan.get("max_parallel_nodes", 1))),
                   "commit_order": [n["id"] for n in batch],
                   "scheduling_decision": plan.get("last_scheduling_decision", {}),
                   "dependency_recovery": [n.get("dependency_recovery") for n in batch if n.get("dependency_recovery")],
                   "coordination_artifact_id": coordination_artifact_id,
                   "coordination_status": coordination["status"],
                   "recovery_decisions": [
                       {"node_id": n["id"], "category": n.get("failure_category"),
                        "action": n.get("recovery_action"), "attempts": n.get("attempts", 0)}
                       for n in batch if n.get("recovery_action")
                   ],
                   "recovery_boundary": "node results were committed serially after capability execution"}
        plan.pop("active_execution_wave", None)
        plan["last_execution_wave"] = summary
        history = list(plan.get("execution_wave_summaries", []))
        history.append({k: summary[k] for k in ("wave_id", "sequence", "status", "started_at", "completed_at", "node_ids", "parallelism")})
        plan["execution_wave_summaries"] = history[-50:]
        rec = self._save(rec, "RUNNING", "execution wave completion recorded", plan=plan)
        wave_artifact_id = self._persist_artifact(task_id, f"execution_wave_{sequence:04d}",
                                                   "execution_wave", json.dumps(summary, sort_keys=True))
        self.store.append_event(task_id, "EXECUTION_WAVE_COMPLETED", "SYSTEM", "orchestrator",
                                {"wave_id": wave_id, "artifact_id": wave_artifact_id,
                                 "status": wave_status, "node_ids": [n["id"] for n in batch]})
        rec = self.store.get(task_id)
        if permanent_failure:
            rec, disposition = self._resolve_stalled_plan(rec, plan)
            return rec, disposition
        if pause_for_retry:
            rec = self._advance(rec, "PAUSED_RETRYABLE", "one or more parallel nodes require a bounded retry", plan=plan)
            return rec, "PAUSED_RETRYABLE"
        return rec, "CONTINUE"

    def run(self, task_id: str, demo_fault: str | None = None, job_id: str | None = None) -> dict:
        rec = self.store.get(task_id)
        if rec["state"] not in ("CONTEXT_READY", "COMPILED", "PLANNED", "PLAN_VALIDATED", "RUNNING", "PAUSED_RETRYABLE", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW"):
            raise IllegalTransition(f"cannot run in {rec['state']}")
        rec = self._apply_saved_budget_forecast(rec)
        # Each planning step is saved, so a run can pick up after any of them.
        if rec["state"] == "CONTEXT_READY":
            spec = compile_spec(rec)
            skill = rec.get("skill") or {}
            pinned_family = (skill.get("manifest") or {}).get("task_family")
            chose_reasoning = ((rec.get("manifest") or {}).get("context_sufficiency") or {}).get("without_sources")
            if chose_reasoning and not pinned_family:
                classification = {"family_id": "reasoned_answer", "confidence": 1.0,
                                  "reason": "the user chose to continue without sources", "signals": [], "source_refs": []}
            elif pinned_family:
                classification = {"family_id": pinned_family,
                                  "confidence": 1.0,
                                  "reason": "task family pinned by the approved, versioned workflow manifest",
                                  "signals": ["approved_skill_manifest"], "source_refs": []}
            else:
                classification = classify_task(spec, self.store.sources(task_id, with_text=True))
            spec["task_family"] = classification["family_id"]
            spec["task_family_classification"] = classification
            rec = self._advance(rec, "COMPILED", "intent compiled and task family classified",
                                spec=spec, demo_fault=demo_fault)
        if rec["state"] == "COMPILED":
            plan = self._plan_for_task(rec)
            validate_plan(plan)
            rec = self._advance(rec, "PLANNED", "task-specific plan compiled", plan=plan)
        if rec["state"] == "PLANNED":
            validate_plan(rec["plan"])
            rec = self._advance(rec, "PLAN_VALIDATED", "plan and capability versions validated")
        if rec["state"] == "PLAN_VALIDATED":
            required_approvals = list((rec.get("spec") or {}).get("required_approvals", []))
            if required_approvals:
                review = ReviewManager(self.store, rec.get("owner_id", "local-user")).request_plan_approval(rec)
                rec = self._advance(rec, "WAITING_FOR_APPROVAL", "execution plan requires human approval",
                                    approval_review_id=review["id"], approval_required_items=required_approvals)
                return rec
            rec = self._advance(rec, "RUNNING", "execution started")
        elif rec["state"] == "WAITING_FOR_APPROVAL":
            review_id = rec.get("approval_review_id")
            if not review_id:
                # A pause without a durable approval record is not safe to resume.
                return rec
            review = self.store.review_request(review_id, rec.get("owner_id", "local-user"))
            if review["status"] != "APPROVED":
                return rec
            rec = self._advance(rec, "RUNNING", "human approval received; execution resumed")
        elif rec["state"] == "WAITING_FOR_REVIEW":
            review_id = rec.get("execution_review_id")
            if not review_id:
                return rec
            review = self.store.review_request(review_id, rec.get("owner_id", "local-user"))
            if review["status"] != "APPROVED":
                return rec
            self.store.clear_task_pause(task_id, rec.get("owner_id", "local-user"))
            rec = self._advance(rec, "RUNNING", "human approved continuation from the exact execution checkpoint")
        elif rec["state"] == "PAUSED_RETRYABLE":
            rec = self._advance(rec, "RUNNING", "retryable workflow resumed")
        rec = self._recover_interrupted(rec)

        while True:
            rec = self.store.get(task_id)
            if job_id:
                control = self.store.job_control_state(job_id)
                if control.get("cancel_requested"):
                    if rec["state"] != "FINALIZED":
                        rec = self._advance(rec, "FINALIZED", "cancelled: user requested cancellation at a safe execution boundary",
                                            outcome=Outcome.CANCELLED.value,
                                            job_cancellation={"job_id": job_id, "requested": True,
                                                              "lease_generation": control.get("lease_generation")})
                        self.store.append_event(task_id, "TASK_CANCELLED_AT_SAFE_BOUNDARY", "USER", rec.get("owner_id", "unknown"),
                                                {"job_id": job_id, "state": rec["state"]})
                    return rec
                if control.get("pause_requested"):
                    if rec["state"] == "RUNNING":
                        rec = self._advance(rec, "PAUSED_RETRYABLE", "user requested pause at a committed DAG-wave boundary",
                                            job_pause={"job_id": job_id, "requested": True,
                                                       "lease_generation": control.get("lease_generation")})
                        self.store.append_event(task_id, "TASK_PAUSED_AT_SAFE_BOUNDARY", "USER", rec.get("owner_id", "unknown"),
                                                {"job_id": job_id, "state": rec["state"]})
                    return rec
            plan = copy.deepcopy(rec["plan"])
            paused = self._pause_for_intervention(rec, plan)
            if paused is not None:
                return paused
            try:
                validate_plan(plan)
            except ValueError as exc:
                return self._finalize_failed(rec, plan, f"persisted plan failed validation: {exc}")
            by_id = {str(n["id"]): n for n in plan["nodes"]}
            # Make failed dependencies explicit before selecting work.
            for node in plan["nodes"]:
                if node["status"] in ("PENDING", "READY", "FAILED_RETRYABLE"):
                    deps = [by_id[str(d)] for d in node.get("depends_on", [])]
                    if any(d["status"] in ("FAILED_FINAL", "SKIPPED", "CANCELLED") for d in deps):
                        node.update(status="SKIPPED", error="dependency cannot succeed")
            ready = [n for n in plan["nodes"] if n["status"] in ("PENDING", "READY", "FAILED_RETRYABLE")
                     and all(by_id[str(d)]["status"] == "SUCCEEDED" for d in n.get("depends_on", []))]
            if not ready:
                rec, disposition = self._resolve_stalled_plan(rec, plan)
                if disposition == "CONTINUE":
                    continue
                return rec
            # Adaptive scheduler prioritizes the longest remaining dependency path.
            # Runtime eligibility still enforces capability and model concurrency limits.
            batch, scheduling_decision = select_execution_batch(plan, ready, self._parallel_eligible)
            plan["last_scheduling_decision"] = scheduling_decision
            rec = self._save(rec, "RUNNING", "workflow scheduler selected the next dependency batch",
                             plan=plan)
            self.store.append_event(task_id, "WORKFLOW_BATCH_SELECTED", "SYSTEM", "workflow_intelligence",
                                    scheduling_decision)
            for node in batch:
                cap = CAPS[node["capability_id"]]
                if node.get("capability_version") != cap.version:
                    node.update(status="FAILED_FINAL", error="registered capability version changed")
                    rec = self._save(rec, "RUNNING", f"{node['id']} capability version unavailable", plan=plan)
                    rec, _ = self._resolve_stalled_plan(rec, plan)
                    return rec
            rec, disposition = self._execute_ready_batch(rec, plan, batch, task_id)
            if disposition in {"FINALIZED", "PAUSED_RETRYABLE", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "ASSEMBLED"}:
                return rec
