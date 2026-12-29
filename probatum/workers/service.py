"""Leased worker for durable, at-least-once Probatum execution.

SQLite is the local/test adapter; PostgreSQL is the production shared queue.
Lease tokens and generations fence stale workers. Task checkpoints and
idempotency keys make interrupted execution resumable.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from typing import Any

from probatum.kernel.lease import LeaseLost, check_lease, lease_context
from probatum.assurance.controller import Assurance
from probatum.kernel.llm import Model, ModelError, optional_model_from_env
from probatum.kernel.provider_health import CircuitOpen, provider_health
from probatum.kernel.budget import BudgetedModel, model_usage_context
from probatum.kernel.store import Conflict, Store, StorageLimitExceeded
from probatum.kernel.task_budget import task_budget_context, current_budget, TaskBudgetExceeded
from probatum.observability.tracing import span
from probatum.observability.metrics import metrics
from probatum.observability.alerts import alerts
from probatum.orchestration.orchestrator import Orchestrator

log = logging.getLogger("probatum.worker")
RETRYABLE = (ModelError, CircuitOpen, TimeoutError, ConnectionError, OSError, sqlite3.OperationalError)
PAUSED_STATES = {
    "PAUSED_RETRYABLE", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW",
    "WAITING_FOR_EXTERNAL", "ASSURING", "REPAIR_PENDING", "ASSEMBLED",
}


class TracedModel:
    """Model decorator that adds content-free model-call spans above the kernel boundary."""
    _probatum_traced_model = True
    def __init__(self, model): self.model = model
    @property
    def identity(self): return getattr(self.model, "identity", None)
    @property
    def supports_concurrent_requests(self): return bool(getattr(self.model, "supports_concurrent_requests", False))
    @property
    def last_usage(self): return getattr(self.model, "last_usage", None)
    @property
    def last_route_metadata(self): return getattr(self.model, "last_route_metadata", {})
    def ask(self, system, user, schema):
        planned_identity = getattr(self.model, "primary_identity", None) or self.identity
        provider = str(planned_identity or "unknown").split("/")[0]
        result = None
        failed = False
        with span("model.call", provider=provider):
            try:
                result = self.model.ask(system, user, schema)
            except BaseException:
                failed = True
                raise
            finally:
                # Record the logical operation even when both providers fail. The
                # router retains usage from every completed response in the route.
                usage = getattr(self.model, "last_usage", None) or {}
                route = getattr(self.model, "last_route_metadata", {}) or {}
                outcome = "failure" if failed else "success"
                if route.get("fallback_used"):
                    recovery_result = "success" if route.get("fallback_succeeded") else "failure"
                    metrics.increment("probatum_events_total", event="provider_recovery", result=recovery_result)
                metrics.increment("probatum_usage_units_total", resource="model_calls", result=outcome)
                if isinstance(usage, dict):
                    def record_amount(resource: str, value: int) -> None:
                        remaining = value
                        while remaining > 0:
                            chunk = min(remaining, 1_000_000)
                            metrics.increment("probatum_usage_units_total", amount=chunk,
                                              resource=resource, result=outcome)
                            remaining -= chunk
                    tokens = usage.get("total_tokens")
                    if isinstance(tokens, int) and tokens > 0:
                        record_amount("model_tokens", tokens)
                    cost = usage.get("cost_microunits")
                    if isinstance(cost, int) and cost > 0:
                        record_amount("provider_cost", cost)
        return result


class TaskWorker:
    def __init__(self, store: Store, producer: Model, evaluator: Model | None = None,
                 blind_evaluator: Model | None = None, worker_id: str | None = None,
                 lease_seconds: int = 120, heartbeat_seconds: int | None = None,
                 planner_enabled: bool | None = None, support_panel_evaluator: Model | None = None,
                 fast_model: Model | None = None):
        self.store = store
        producer = producer if getattr(producer, "_probatum_traced_model", False) else TracedModel(producer)
        evaluator = evaluator or producer
        evaluator = evaluator if getattr(evaluator, "_probatum_traced_model", False) else TracedModel(evaluator)
        blind_evaluator = (blind_evaluator if getattr(blind_evaluator, "_probatum_traced_model", False) else TracedModel(blind_evaluator)) if blind_evaluator else None
        self.producer = BudgetedModel(store, producer)
        self.evaluator = BudgetedModel(store, evaluator)
        self.blind_evaluator = BudgetedModel(store, blind_evaluator) if blind_evaluator else None
        fast_model = fast_model if getattr(fast_model, "_probatum_traced_model", False) else (TracedModel(fast_model) if fast_model else None)
        self.fast_model = BudgetedModel(store, fast_model) if fast_model else None
        self.worker_id = worker_id or f"probatum-worker-{uuid.uuid4().hex[:10]}"
        self.lease_seconds = max(30, int(lease_seconds))
        self.heartbeat_seconds = max(5, int(heartbeat_seconds or self.lease_seconds // 3))
        self.orchestrator = Orchestrator(
            store, self.producer, planner_enabled=planner_enabled,
            budget_options={
                "blind_evaluator_configured": self.blind_evaluator is not None,
                "support_panel_configured": support_panel_evaluator is not None,
                "independent_evaluator": self.evaluator.identity != self.producer.identity,
            }, fast_model=self.fast_model)
        self.assurance = Assurance(store, self.producer, self.evaluator, self.blind_evaluator,
                                   BudgetedModel(store, TracedModel(support_panel_evaluator)) if support_panel_evaluator else None)

    def _emit_alert(self, kind: str, **kwargs) -> None:
        item = alerts.emit(kind, **kwargs)
        if item:
            try: self.store.record_operational_alert(item.__dict__)
            except Exception: log.exception("could not persist operational alert")

    def _finalize_limited_task(self, task_id: str, resource: str, message: str) -> None:
        """Move a budget-exhausted task to an explicit terminal LIMITED outcome."""
        try:
            rec = self.store.get(task_id)
            if rec.get("state") != "FINALIZED":
                self.orchestrator._advance(rec, "FINALIZED", f"blocked: budget exhausted: {resource}",
                    outcome="LIMITED", assurance_error=message[:500], budget_exhaustion={"resource":resource,"outcome":"LIMITED"})
        except Exception:
            log.exception("could not finalize task with LIMITED outcome: %s", task_id)

    def _execute_task(self, job: dict) -> dict:
        task_id = job["task_id"]
        task = self.store.get(task_id)
        payload = job.get("payload") or {}
        kind = payload.get("kind", "TASK_RUN")
        # A reusable-workflow test is a separate model workload that happens to
        # reuse the source task's fixture documents. Keep its hard task budget
        # separate so it cannot consume the budget reserved for the original run.
        budget_task_id = task_id
        if kind == "SKILL_TEST":
            budget_task_id = f"{task_id}:skill-test:{payload.get('skill_id', 'unknown')}:v{payload.get('skill_version', 1)}"
        with task_budget_context(budget_task_id, store=self.store), model_usage_context(task_id, str(task.get("owner_id", "local-user")),
                                 str(task.get("tenant_id", f"tenant:{task.get('owner_id', 'local-user')}"))), span("task.execute", task_id=task_id, tenant_id=str(task.get("tenant_id", "")), job_id=str(job.get("id", ""))):
            if kind == "SKILL_TEST":
                result = self._execute_skill_test(job)
            else:
                if kind != "TASK_RUN":
                    raise ValueError(f"unsupported durable job kind: {kind}")
                result = self._execute_task_scoped(job)
            budget = current_budget()
            if budget: budget.check_elapsed()
        metrics.increment("probatum_events_total", event="task_outcome", result="success" if result.get("outcome") == "COMPLETED" else "unknown")
        return result

    def _execute_skill_test(self, job: dict) -> dict:
        """Execute a version/hash-pinned skill test through the durable lease."""
        import hashlib
        import json
        from probatum.skills.testing import run_tests

        payload = job.get("payload") or {}
        skill_id = str(payload.get("skill_id", ""))
        owner = str(payload.get("owner_id", ""))
        if not skill_id or not owner:
            raise ValueError("durable skill test is missing its skill or owner identity")
        task = self.store.get(job["task_id"])
        if str(task.get("owner_id")) != owner:
            raise Conflict("skill test owner does not own its source task")
        skill = self.store.get_skill(skill_id, owner)
        if skill["task_id"] != job["task_id"]:
            raise Conflict("skill test job references a different source task")
        manifest = skill["manifest"]
        canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        if skill["status"] != "TESTING":
            raise Conflict("skill is not in the TESTING state")
        if int(manifest.get("version", 1)) != int(payload.get("skill_version", 0)):
            raise Conflict("skill test version no longer matches the queued version")
        if digest != payload.get("manifest_sha256"):
            raise Conflict("skill manifest changed after its test was queued")

        fixtures = self.store.sources(job["task_id"], with_text=True)
        results = run_tests(manifest, self.producer, self.evaluator, fixtures, self.blind_evaluator)

        latest = self.store.get_skill(skill_id, owner)
        latest_raw = json.dumps(latest["manifest"], sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(latest_raw.encode()).hexdigest() != digest:
            raise Conflict("skill manifest changed while its tests were running")
        updated = latest["manifest"]
        updated["test_results"] = results
        passed = bool(results.get("results")) and all(item.get("passed") for item in results["results"])
        final_status = "REVIEW_REQUIRED" if passed else "DRAFT"
        self.store.save_skill(skill_id, final_status, updated)
        return {"state": "FINALIZED", "outcome": "COMPLETED", "skill_id": skill_id,
                "skill_version": int(manifest.get("version", 1)), "skill_status": final_status,
                "test_results": results}

    def _reset_failed_skill_test(self, job: dict) -> None:
        payload = job.get("payload") or {}
        if payload.get("kind") != "SKILL_TEST" or not payload.get("skill_id"):
            return
        try:
            skill = self.store.get_skill(str(payload["skill_id"]), str(payload.get("owner_id", "")))
            if skill["status"] == "TESTING":
                self.store.save_skill(skill["id"], "DRAFT", skill["manifest"])
        except Exception:
            log.exception("could not reset failed skill test status: %s", payload.get("skill_id"))

    def _execute_task_scoped(self, job: dict) -> dict:
        task_id = job["task_id"]
        # Keep the internal synchronous compatibility entry point usable by
        # callers that are resuming a task directly rather than from a durable
        # queue claim. Production run_once always supplies the persisted job ID.
        job_id = job.get("id")
        payload = job.get("payload") or {}
        rec = self.store.get(task_id)
        # A task resuming directly at an assurance review may bypass the
        # orchestrator's run loop; restore its persisted model budget here too.
        rec = self.orchestrator._apply_saved_budget_forecast(rec)
        assurance_wait = rec["state"] == "WAITING_FOR_REVIEW" and bool(rec.get("assurance_review_id"))
        if rec["state"] in {
            "CONTEXT_READY", "COMPILED", "PLANNED", "PLAN_VALIDATED", "RUNNING", "PAUSED_RETRYABLE", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW"
        } and not assurance_wait:
            self.orchestrator.run(task_id, payload.get("demo_fault"), job_id=job_id)
        rec = self.store.get(task_id)
        if job_id and rec["state"] in {"ASSEMBLED", "ASSURING", "REPAIR_PENDING", "WAITING_FOR_REVIEW"}:
            control = self.store.job_control_state(job_id)
            if control.get("cancel_requested") and rec["state"] != "FINALIZED":
                # Assurance has not started or is at its next task-level boundary.
                # Enter ASSURING when needed so the audit trail remains state-machine valid.
                if rec["state"] == "ASSEMBLED":
                    rec = self.orchestrator._advance(rec, "ASSURING", "assurance boundary entered before cancellation")
                rec = self.orchestrator._advance(rec, "FINALIZED", "cancelled: user requested cancellation before assurance",
                    outcome="CANCELLED", job_cancellation={"job_id": job_id, "requested": True,
                    "lease_generation": control.get("lease_generation"), "boundary": "before_assurance"})
                self.store.append_event(task_id, "TASK_CANCELLED_BEFORE_ASSURANCE", "USER",
                    rec.get("owner_id", "unknown"), {"job_id": job_id, "lease_generation": control.get("lease_generation")})
                return rec
            if control.get("pause_requested"):
                if rec["state"] == "ASSEMBLED":
                    rec = self.orchestrator._advance(rec, "ASSURING", "assurance boundary entered before pause")
                if rec["state"] in {"ASSURING", "REPAIR_PENDING"}:
                    if rec["state"] == "REPAIR_PENDING":
                        rec = self.orchestrator._advance(rec, "ASSURING", "resume assurance state to honor pause boundary")
                    rec = self.orchestrator._advance(rec, "PAUSED_RETRYABLE", "user requested pause before assurance execution",
                        job_pause={"job_id": job_id, "requested": True,
                                   "lease_generation": control.get("lease_generation"), "boundary": "before_assurance"})
                    self.store.append_event(task_id, "TASK_PAUSED_BEFORE_ASSURANCE", "USER",
                        rec.get("owner_id", "unknown"), {"job_id": job_id, "lease_generation": control.get("lease_generation")})
                    return rec
        if rec["state"] in {"ASSEMBLED", "ASSURING", "REPAIR_PENDING"} or (
                rec["state"] == "WAITING_FOR_REVIEW" and bool(rec.get("assurance_review_id"))):
            with span("assurance.check", task_id=task_id):
                self.assurance.run(task_id)
        return self.store.get(task_id)

    def _heartbeat_loop(self, job: dict, stop: threading.Event, lease_lost: threading.Event) -> None:
        while not stop.wait(self.heartbeat_seconds):
            try:
                ok = self.store.heartbeat_job(job["id"], self.worker_id, job["lease_token"], self.lease_seconds)
                if not ok:
                    lease_lost.set()
                    log.error("job lease lost: %s", job["id"])
                    return
            except Exception:
                # A temporary heartbeat failure is not proof of lease loss. The
                # final fenced write will decide whether this worker still owns it.
                log.exception("job heartbeat failed: %s", job["id"])

    @staticmethod
    def _final_status(rec: dict) -> tuple[str, str | None]:
        state = rec.get("state")
        outcome = rec.get("outcome")
        if state == "FINALIZED":
            if outcome == "CANCELLED":
                return "CANCELLED", rec.get("assurance_error")
            if outcome in {"FAILED", "BLOCKED"}:
                return "FAILED", rec.get("assurance_error")
            return "SUCCEEDED", None
        if state in PAUSED_STATES:
            return "PAUSED", rec.get("assurance_error")
        if state in {"FAILED", "CANCELLED", "BLOCKED"}:
            return "FAILED", rec.get("assurance_error") or state
        return "PAUSED", rec.get("assurance_error") or f"Task stopped in {state}; resume is available."

    def run_once(self, job_id: str | None = None, force_due: bool = False) -> dict | None:
        job = self.store.claim_job(self.worker_id, self.lease_seconds, job_id=job_id, force_due=force_due)
        if not job:
            return None
        stop, lease_lost = threading.Event(), threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat_loop, args=(job, stop, lease_lost), daemon=True)
        heartbeat.start()
        try:
            created = job.get("created_at")
            if created:
                try:
                    from datetime import datetime, timezone
                    queued_at = datetime.fromisoformat(str(created))
                    if queued_at.tzinfo is None: queued_at = queued_at.replace(tzinfo=timezone.utc)
                    metrics.observe("probatum_queue_wait_seconds", max(0.0, (datetime.now(timezone.utc)-queued_at).total_seconds()))
                except (TypeError, ValueError):
                    pass
            def owns_lease() -> bool:
                return not lease_lost.is_set() and self.store.holds_job_lease(job["id"], self.worker_id, job["lease_token"])

            with lease_context(owns_lease):
                rec = self._execute_task(job)
                check_lease()
            status, error = self._final_status(rec)
            return self.store.finish_job(job["id"], self.worker_id, job["lease_token"], status, error)
        except LeaseLost:
            # The job belongs to someone else now: write nothing further.
            log.error("stopped work after losing the job lease: %s", job["id"])
            return self.store.job(job["id"])
        except TaskBudgetExceeded as exc:
            metrics.increment("probatum_events_total", event="budget_exhausted", result="limited")
            self._emit_alert("budget_exhaustion", severity="warning", fingerprint=job["task_id"], details={"resource":exc.resource})
            self._finalize_limited_task(job["task_id"], exc.resource, str(exc))
            try:
                self.store.append_event(job["task_id"], "BUDGET_EXHAUSTED", "SYSTEM", self.worker_id,
                    {"resource": exc.resource, "limit": exc.limit, "used": exc.used, "outcome": "LIMITED"})
            except Exception: log.exception("could not append budget exhaustion event")
            return self.store.finish_job(job["id"], self.worker_id, job["lease_token"], "FAILED",
                                         f"BUDGET_EXHAUSTED:{exc.resource}; task outcome is LIMITED")
        except StorageLimitExceeded as exc:
            metrics.increment("probatum_events_total", event="budget_exhausted", result="limited")
            self._emit_alert("budget_exhaustion", severity="warning", fingerprint=job["task_id"], details={"resource":"tenant_quota"})
            self._finalize_limited_task(job["task_id"], "tenant_quota", str(exc))
            try: self.store.append_event(job["task_id"], "BUDGET_EXHAUSTED", "SYSTEM", self.worker_id,
                {"resource":"tenant_quota", "outcome":"LIMITED", "message":str(exc)[:200]})
            except Exception: log.exception("could not append tenant quota exhaustion event")
            return self.store.finish_job(job["id"], self.worker_id, job["lease_token"], "FAILED", "BUDGET_EXHAUSTED:tenant_quota; task outcome is LIMITED")
        except RETRYABLE as exc:
            if isinstance(exc, (ModelError, CircuitOpen)):
                provider = str(getattr(self.producer, "identity", "unknown"))
                snapshot = provider_health.snapshot().get(provider, {})
                if snapshot.get("status") == "OPEN":
                    self._emit_alert("provider_outage", severity="critical", fingerprint=provider, details={"component":provider})
                metrics.increment("probatum_events_total", event="provider_failure", result="failure")
            if isinstance(exc, ModelError) and not getattr(exc, "retryable", False):
                metrics.increment("probatum_events_total", event="task_outcome", result="failure")
                self._reset_failed_skill_test(job)
                return self.store.finish_job(job["id"], self.worker_id, job["lease_token"], "FAILED",
                                             f"{type(exc).__name__}: {exc}")
            delay = min(60, 2 ** min(job["attempts"], 6))
            try:
                updated = self.store.retry_job(job["id"], self.worker_id, job["lease_token"],
                                               f"{type(exc).__name__}: {exc}", delay_seconds=delay)
                if updated.get("status") == "FAILED":
                    self._reset_failed_skill_test(job)
                metrics.increment("probatum_events_total", event="retry", result="unknown")
                return updated
            except Conflict:
                log.exception("cannot requeue job after lease loss: %s", job["id"])
                raise
        except Exception as exc:
            metrics.increment("probatum_events_total", event="task_outcome", result="failure")
            if "storage" in type(exc).__name__.lower() or "object" in type(exc).__name__.lower():
                self._emit_alert("storage_failure", severity="critical", fingerprint=job["task_id"], details={"component":"worker_storage"})
                metrics.increment("probatum_events_total", event="storage_failure", result="failure")
            log.exception("job failed permanently: %s", job["id"])
            if int(job.get("attempts", 0)) >= 2:
                self._emit_alert("repeated_failure", severity="warning", fingerprint=job["task_id"], details={"component":"worker", "count":int(job.get("attempts", 0))})
            self._reset_failed_skill_test(job)
            try:
                return self.store.finish_job(job["id"], self.worker_id, job["lease_token"],
                                             "FAILED", f"{type(exc).__name__}: {exc}")
            except Conflict:
                log.exception("cannot finalize job after lease loss: %s", job["id"])
                raise
        finally:
            stop.set()
            heartbeat.join(timeout=2)

    def serve(self, poll_seconds: float = 1.0, stop_event: threading.Event | None = None) -> None:
        stop_event = stop_event or threading.Event()
        self.store.register_worker(self.worker_id, {"role": "task-worker"})
        retention_interval = max(60, int(os.environ.get("PROBATUM_RETENTION_SWEEP_SECONDS", "900")))
        next_retention_sweep = 0.0
        while not stop_event.is_set():
            try:
                self.store.heartbeat_worker(self.worker_id, "READY")
                if time.monotonic() >= next_retention_sweep:
                    try:
                        self.store.run_retention_sweep()
                    except Exception:
                        log.exception("object retention sweep failed")
                    next_retention_sweep = time.monotonic() + retention_interval
                result = self.run_once()
                if result is None:
                    stop_event.wait(max(0.1, poll_seconds))
            except Exception as exc:
                log.exception("worker iteration failed")
                try: self.store.heartbeat_worker(self.worker_id, "DEGRADED", f"{type(exc).__name__}: {exc}")
                except Exception: log.exception("worker health update failed")
                stop_event.wait(max(1.0, poll_seconds))
        self.store.heartbeat_worker(self.worker_id, "STOPPED")


def worker_from_env() -> TaskWorker:
    from probatum.kernel.llm import HttpModel, model_from_env

    from probatum.security.secrets import load_secret
    store = Store(os.environ.get("PROBATUM_DB", "probatum.db"))
    producer = model_from_env("PRIMARY")
    fast = optional_model_from_env("FAST")
    evaluator = model_from_env("EVAL") if (load_secret("EVAL_API_KEY") or os.environ.get("EVAL_MODEL", "").strip()) else producer
    blind = HttpModel.from_env("BLIND") if load_secret("BLIND_API_KEY") else None
    panel = HttpModel.from_env("PANEL") if load_secret("PANEL_API_KEY") else None
    return TaskWorker(store, producer, evaluator, blind,
                      lease_seconds=int(os.environ.get("PROBATUM_JOB_LEASE_SECONDS", "120")),
                      planner_enabled=os.environ.get("PROBATUM_ENABLE_LLM_PLANNER", "0") == "1",
                      support_panel_evaluator=panel, fast_model=fast)
