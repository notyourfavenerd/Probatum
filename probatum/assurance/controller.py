"""Assurance Controller (blueprint 6.9). Models judge; code computes the final status."""
import copy
import json

from probatum.kernel.verdicts import CRITERION_ORDER, worst_by_key
from probatum.observability.tracing import span
from probatum.observability.metrics import metrics
from probatum.assurance.gates import GATES, gate_results, rid
from probatum.assurance.record import build_record, persist_canonical_assurance
from probatum.assurance.repair import MAX_REPAIRS, problems, repair_report
from probatum.assurance.profiles import required_gates
from probatum.auditors.execution import audit_execution
from probatum.evaluators.alignment import check_alignment
from probatum.evaluators.blind import blind_review
from probatum.contracts import Check, IntentContract
from probatum.evaluators.review import review_report
from probatum.kernel.disposition import decide
from probatum.kernel.llm import Model, ModelError
from probatum.kernel.provenance import PRODUCER, JUDGE, Witness, answered, actual_independence
from probatum.kernel.store import Store
from probatum.reviews.service import ReviewManager
from probatum.kernel.tasks import carry, task_from
from probatum.validators.citations import check_citations, given_text
from probatum.verifiers.evidence import check_support
from probatum.verifiers.reconciliation import reconcile_evidence
from probatum.assurance.epistemics import build_claim_uncertainty_ledger
from probatum.assurance.reviewer_panel import check_support_panel
from probatum.assurance.family import run_family_assurance


class Assurance:
    def __init__(self, store: Store, producer: Model, evaluator: Model, blind_evaluator: Model | None = None,
                 support_panel_evaluator: Model | None = None):
        self.store, self.producer, self.evaluator = store, producer, evaluator
        self.blind_evaluator = blind_evaluator
        self.support_panel_evaluator = support_panel_evaluator

    def _arts(self, task_id: str) -> dict:
        return {a["node_id"]: json.loads(a["content"]) for a in self.store.artifacts(task_id)}

    def _save(self, rec, state, reason, **changes):
        self.store.save(rec["task_id"], rec["version"], state, carry(rec, **changes), reason)
        return self.store.get(rec["task_id"])

    def _move(self, rec, to, reason, **changes):
        t = task_from(rec)
        t.move(to, reason)
        return self._save(rec, t.state, reason, **changes)

    def _put(self, task_id, node, kind, content):
        self.store.add_artifact(task_id, node, kind, json.dumps(content))

    def _pause_at_safe_boundary(self, task_id: str, stage: str) -> dict | None:
        """Pause only after the current assurance artifact has been committed."""
        rec = self.store.get(task_id)
        if rec["state"] != "ASSURING":
            return None
        owner_id = rec.get("owner_id", "local-user")
        control = self.store.task_control(task_id, owner_id)
        if not control.get("pause_requested"):
            return None
        review = ReviewManager(self.store, owner_id).request_assurance_intervention(rec, control, stage)
        self.store.clear_task_pause(task_id, owner_id)
        return self._move(rec, "WAITING_FOR_REVIEW", "assurance paused at a completed artifact boundary",
                          assurance_review_id=review["id"], assurance_stage=stage)

    def run(self, task_id: str) -> dict:
        rec = self.store.get(task_id)
        if rec["state"] == "WAITING_FOR_REVIEW" and rec.get("assurance_review_id"):
            review = self.store.review_request(rec["assurance_review_id"], rec.get("owner_id", "local-user"))
            if review["status"] != "APPROVED":
                return rec
            self.store.clear_task_pause(task_id, rec.get("owner_id", "local-user"))
            rec = self._move(rec, "ASSURING", "human approved continuation from the exact assurance checkpoint",
                             last_assurance_review_id=review["id"], assurance_review_id=None)
        if rec["state"] == "ASSEMBLED":
            rec = self._move(rec, "ASSURING", "assurance started")
        if rec["state"] not in ("ASSURING", "REPAIR_PENDING"):
            return rec
        # Per-task copy: record which models answer without sharing state between tasks.
        bound = copy.copy(self)
        for name, role in (("producer", PRODUCER), ("evaluator", JUDGE),
                           ("blind_evaluator", "BLIND"), ("support_panel_evaluator", JUDGE)):
            model = getattr(self, name)
            if model is not None:
                setattr(bound, name, Witness(model, self.store, task_id, role))
        family_id = str((rec.get("spec") or {}).get("task_family", "research_report"))
        if family_id in {"content_transformation", "structured_data_analysis", "project_planning", "reasoned_answer"}:
            try:
                return run_family_assurance(bound, rec)
            except ModelError as e:
                return self._save(self.store.get(task_id), self.store.get(task_id)["state"],
                                  f"family assurance paused: {e}", assurance_error=str(e))
        try:
            return bound._loop(rec)
        except ModelError as e:  # pause; run again to resume without redoing finished checks
            return self._save(self.store.get(task_id), self.store.get(task_id)["state"], f"paused: {e}", assurance_error=str(e))

    def _loop(self, rec):
        tid = rec["task_id"]
        paused = self._pause_at_safe_boundary(tid, "assurance_start")
        if paused is not None:
            return paused
        A = self._arts(tid)
        quotes = {f["id"]: f for f in A["quote_check"]["verified"]}
        if "evidence_reconciliation" not in A:
            self._put(tid, "evidence_reconciliation", "evidence_reconciliation",
                      reconcile_evidence(self.evaluator, list(quotes.values()),
                                         self.store.sources(tid, with_text=False)))
            paused = self._pause_at_safe_boundary(tid, "evidence_reconciliation")
            if paused is not None:
                return paused
            A = self._arts(tid)
        r = 1
        while rid("write", r + 1) in A:
            r += 1
        while True:
            md = A[rid("write", r)]["markdown"]
            if rid("check", r) not in A:
                self._put(tid, rid("check", r), "validation", check_citations(md, set(quotes), given_text(rec)))
                paused = self._pause_at_safe_boundary(tid, rid("check", r))
                if paused is not None:
                    return paused
            if rid("support", r) not in A:
                secondary = self.support_panel_evaluator
                self._put(tid, rid("support", r), "evaluation",
                          check_support_panel(self.evaluator, secondary, md, quotes, r))
                paused = self._pause_at_safe_boundary(tid, rid("support", r))
                if paused is not None:
                    return paused
            if rid("review", r) not in A:
                self._put(tid, rid("review", r), "evaluation", review_report(self.evaluator, rec, md, quotes, r))
                paused = self._pause_at_safe_boundary(tid, rid("review", r))
                if paused is not None:
                    return paused
            A = self._arts(tid)
            if rid("alignment", r) not in A:
                self._put(tid, rid("alignment", r), "alignment_check",
                          check_alignment(rec["contract"], A[rid("review", r)]))
                paused = self._pause_at_safe_boundary(tid, rid("alignment", r))
                if paused is not None:
                    return paused
            if rid("execution_audit", r) not in A:
                self._put(tid, rid("execution_audit", r), "execution_audit",
                          audit_execution(self.store.get(tid), self.store))
                paused = self._pause_at_safe_boundary(tid, rid("execution_audit", r))
                if paused is not None:
                    return paused
            if rid("blind", r) not in A:
                profile = rec.get("plan", {}).get("assurance_profile", "STANDARD")
                if profile == "STRICT" and self.blind_evaluator is not None:
                    self._put(tid, rid("blind", r), "blind_evaluation",
                              blind_review(self.blind_evaluator, rec["original_request"], rec["spec"],
                                           md, self.store.sources(tid, with_text=True)))
                else:
                    self._put(tid, rid("blind", r), "blind_evaluation",
                              {"status": "UNKNOWN", "evaluator_id": "blind_evaluator",
                               "limitations": ["No separately configured blind evaluator was available."],
                               "independence": "NOT_RUN"})
                paused = self._pause_at_safe_boundary(tid, rid("blind", r))
                if paused is not None:
                    return paused
            A = self._arts(tid)
            ledger_node = f"claim_uncertainty_{r}"
            if ledger_node not in A:
                ledger = build_claim_uncertainty_ledger(
                    A[rid("support", r)]["statements"], list(quotes.values()),
                    self.store.sources(tid, with_text=False), A.get("evidence_reconciliation"),
                    list(A.get("research", {}).get("unread", [])) +
                    [f"Excluded source: {ref}" for ref in A.get("research", {}).get("excluded", [])],
                )
                self._put(tid, ledger_node, "claim_uncertainty_ledger", ledger)
                paused = self._pause_at_safe_boundary(tid, ledger_node)
                if paused is not None:
                    return paused
                A = self._arts(tid)
            g = gate_results(A[rid("check", r)], A[rid("support", r)], A[rid("review", r)], len(quotes),
                             A[rid("alignment", r)], A[rid("execution_audit", r)], A[rid("blind", r)],
                             A.get("evidence_reconciliation"), A.get(ledger_node))
            failed_gates = [key for key, value in g.items() if value is not Check.PASS]
            for _gate in failed_gates:
                metrics.increment("probatum_events_total", event="gate_failure", result="failure")
            repairable = any(g[k] is not Check.PASS for k in ("citations", "claim_support", "review"))
            if not repairable or r - 1 >= MAX_REPAIRS:
                return self._finish(rec, A, quotes, r)
            rec = self.store.get(tid)
            if rec["state"] == "ASSURING":
                rec = self._move(rec, "REPAIR_PENDING", f"round {r} gates not met", assurance_error=None)
            with span("repair.execute", task_id=tid):
                new = repair_report(self.producer, md, problems(A, r), quotes, rec["spec"])
            self._put(tid, rid("write", r + 1), "report", {"markdown": new.markdown, "repair_of": r})
            A = self._arts(tid)
            rec = self._move(self.store.get(tid), "ASSURING", "repair written; re-running all checks")
            paused = self._pause_at_safe_boundary(tid, rid("write", r + 1))
            if paused is not None:
                return paused
            r += 1

    def _finish(self, rec, A, quotes, last):
        tid = rec["task_id"]
        gates = {r: gate_results(A[rid("check", r)], A[rid("support", r)], A[rid("review", r)], len(quotes),
                                 A[rid("alignment", r)], A[rid("execution_audit", r)], A[rid("blind", r)],
                                 A.get("evidence_reconciliation"), A.get(f"claim_uncertainty_{r}"))
                 for r in range(1, last + 1)}
        final, recovery = last, []
        if last > 1:
            regressed = [k for k in GATES if gates[last][k] is not Check.PASS and gates[last - 1][k] is Check.PASS]
            fixed = [k for k in GATES if gates[last - 1][k] is not Check.PASS and gates[last][k] is Check.PASS]
            if regressed:
                final = last - 1
            recovery.append({"event": "repair", "from_round": last - 1, "to_round": last, "fixed_gates": fixed,
                             "result": f"rejected: regression in {', '.join(regressed)}; kept the earlier report" if regressed else "accepted"})
        g, review = gates[final], A[rid("review", final)]
        contract = IntentContract.model_validate(rec["contract"])
        crit = {c["id"]: {"MET": Check.PASS, "NOT_MET": Check.FAIL}.get(c["verdict"], Check.UNKNOWN) for c in worst_by_key(review["criteria"], "id", CRITERION_ORDER).values()}
        ind = actual_independence(self.store, tid)
        writers = answered(self.store, tid, PRODUCER)
        limits = list(rec["manifest"]["limitations"])
        source_revocations = self.store.source_revocations_for_task(tid)
        if source_revocations:
            limits.append(
                f"{len(source_revocations)} source revocation event(s) affect this task. Existing generated artifacts were not automatically rewritten; reassess claims derived from withdrawn context before relying on the deliverable."
            )
        if ind == "SAME_MODEL":
            limits.append("the reviewer is the same model as the writer, so its judgements are not independent")
        elif ind == "NOT_ESTABLISHED":
            limits.append("which models wrote and judged this task was not fully recorded, so reviewer independence is not established")
        limits += A.get(rid("blind", final), {}).get("not_reviewed", [])
        if writers & answered(self.store, tid, "BLIND"):
            g = {**g, "blind": Check.UNKNOWN}
            limits.append("the blind evaluator also wrote part of this task, so its result is not independent")
        for ref in A["research"].get("excluded", []):
            limits.append(f"source {ref} was unavailable during research, so nothing in the report relies on it")
        limits += A["research"].get("unread", [])
        reconciliation = A.get("evidence_reconciliation", {"status": "UNKNOWN"})
        if reconciliation.get("status") == "REVIEW_RECOMMENDED":
            limits.append("Cross-source assessment identified candidate material contradictions. The system has not selected which source is correct; human review is required.")
        elif reconciliation.get("status") == "UNKNOWN":
            limits.append("Cross-source evidence reconciliation was incomplete or inconclusive; claims should be reviewed before relying on the result.")
        uncertainty_ledger = A.get(f"claim_uncertainty_{final}", {"status": "UNKNOWN", "summary": {}})
        if uncertainty_ledger.get("status") != "PASS":
            limits.append("The claim-level uncertainty ledger contains unresolved support, provenance, revocation or cross-source uncertainty; inspect the ledger before relying on the deliverable.")
        profile = rec.get("plan", {}).get("assurance_profile", "STANDARD")
        required = required_gates(profile)
        if profile == "STRICT" and not self.blind_evaluator:
            limits.append("STRICT assurance requires a separately configured blind evaluator; blind result is UNKNOWN")
        outcome = decide(contract, crit, g, required, tuple(limits)).value
        reasons = [f"gate {k}: {g[k].value.lower()}" for k in sorted(required) if g[k] is not Check.PASS]
        reasons += [f"criterion {c['id']}: {c['verdict'].lower()}" for c in review["criteria"] if c["verdict"] != "MET"]
        reasons += limits
        record = build_record(rec, A, self.store.sources(tid), ", ".join(sorted(map(str, writers))) or None, quotes, final, g, crit, review, ind,
                              limits, recovery, outcome, reasons, required_gates=sorted(required),
                              assurance_profile=profile)
        from probatum.assurance.record import tool_action_summary
        record["tools_and_actions"] = {**record.get("tools_and_actions", {}), **tool_action_summary(self.store, tid)}
        canonical_record = persist_canonical_assurance(self.store, tid, record, version_tag=f"round-{final}")
        self._put(tid, "assurance_record", "assurance_record", canonical_record)
        rec = self.store.get(tid)
        rec = self._save(rec, rec["state"], "outcome computed", outcome=outcome, final_round=final,
                         assurance_error=None, assurance_record=canonical_record, oar=canonical_record)
        return self._move(rec, "FINALIZED", f"assured: {outcome}")
