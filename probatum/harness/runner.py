"""Runs a case through the platform or a single-prompt baseline, in process (no HTTP)."""
import copy
import json
import tempfile
import time

from pydantic import BaseModel

from probatum.agents.schemas import Report
from probatum.agents.writer import SEEDED_SENTENCE as SEEDED
from probatum.assurance.controller import Assurance
from probatum.context.manager import Context
from probatum.intent.intake import Intake
from probatum.kernel.llm import ModelError
from probatum.kernel.store import Store
from probatum.orchestration.orchestrator import Orchestrator


class Counting:
    """Wraps a model: counts calls and optionally paces them (free tiers have per-minute limits)."""

    def __init__(self, model, delay: float = 0.0, sleep=time.sleep):
        self.model, self.delay, self.sleep, self.calls = model, delay, sleep, 0
        self.identity = getattr(model, "identity", None)

    def ask(self, system, user, schema):
        if self.calls and self.delay:
            self.sleep(self.delay)
        self.calls += 1
        return self.model.ask(system, user, schema)


def _sources(case: dict) -> list[dict]:
    srcs = list(case["sources"])
    if case.get("fault") == "source_unavailable" and srcs:
        srcs = srcs[1:]  # the baseline loses the same source the platform does
    return srcs


class Baseline(BaseModel):
    markdown: str


def run_baseline(case: dict, producer) -> dict:
    t0 = time.time()
    body = "\n".join(f"[{s['name']}]\n{s['text']}" for s in _sources(case))
    ask = f"{case['request']}\n{case.get('answer', '')}\n\nSOURCES:\n{body}"
    md = producer.ask("Write the requested report using the sources. Reply in Markdown.", ask, Report).markdown
    if case.get("fault") == "unsupported_claim":
        md += f"\n\n{SEEDED}."
    return {"pipeline": "baseline", "outcome": "CLAIMED_COMPLETE", "report": md, "asked": False,
            "seconds": round(time.time() - t0, 2)}


def run_platform(case: dict, producer, evaluator, max_resumes: int = 3, skill_manifest: dict | None = None,
                 blind_evaluator=None) -> dict:
    t0 = time.time()
    store = Store(tempfile.mkdtemp() + "/b.db")
    intake, ctx = Intake(store, producer), Context(store, None)
    orch, asr = Orchestrator(store, producer), Assurance(store, producer, evaluator, blind_evaluator)
    out = {"pipeline": "platform", "report": "", "asked": False}
    try:
        tid = intake.receive(case["request"])
        if skill_manifest is not None:
            # Draft skills are executed in an isolated test harness. The in-memory
            # snapshot is marked approved for this test run only; no persistent
            # registry status is changed and production invocation still requires approval.
            test_manifest = copy.deepcopy(skill_manifest)
            test_manifest["approval_status"] = "APPROVED"
            snapshot = {"id": test_manifest["skill_id"], "name": test_manifest["name"],
                        "version": int(test_manifest["version"]), "manifest": test_manifest}
            store.save(tid, 1, "GATEWAY_RECORDED", {"skill": snapshot}, "isolated skill test invocation")
        rec = intake.draft(tid)
        out["asked"] = bool(rec["contract"]["decision_critical_unknowns"])
        for _ in range(2):
            if not rec["contract"]["decision_critical_unknowns"]:
                break
            rec = intake.draft(tid, case.get("answer") or "No preference; use sensible defaults.")
        if rec["contract"]["decision_critical_unknowns"]:
            return {**out, "outcome": "STUCK_CLARIFYING", "seconds": round(time.time() - t0, 2)}
        intake.confirm(tid, rec["version"])
        if not case["sources"]:
            return {**out, "outcome": "CONTEXT_INSUFFICIENT", "seconds": round(time.time() - t0, 2)}
        for s in case["sources"]:
            if "kind" in s:  # a saved source replayed by a workflow test
                ctx.add_snapshot(tid, s["kind"], s["name"], s["text"], s["trust_class"], s["extraction_status"])
            else:
                ctx.add_file(tid, s["name"], s["text"])
        if ctx.finalize(tid)["state"] == "CONTEXT_INSUFFICIENT":
            return {**out, "outcome": "CONTEXT_INSUFFICIENT", "seconds": round(time.time() - t0, 2)}
        for _ in range(max_resumes):  # a paused run (rate limit) is resumed, as a user would
            state = store.get(tid)["state"]
            if state in ("CONTEXT_READY", "RUNNING", "PAUSED_RETRYABLE"):
                orch.run(tid, case.get("fault"))
            asr.run(tid)
            if store.get(tid)["state"] == "FINALIZED":
                break
        rec = store.get(tid)
        arts = {a["node_id"]: a["content"] for a in store.artifacts(tid)}
        record = json.loads(arts["assurance_record"]) if "assurance_record" in arts else None
        actual_plan = rec.get("plan") or {}
        expected_nodes = [(n["id"], n["capability_id"], list(n.get("depends_on", [])))
                          for n in (skill_manifest or {}).get("workflow_graph", {}).get("nodes", [])]
        actual_nodes = [(n["id"], n["capability_id"], list(n.get("depends_on", []))) for n in actual_plan.get("nodes", [])]
        graph_match = bool(skill_manifest is None or (actual_plan.get("plan_kind") == "SKILL_EXECUTION" and actual_nodes == expected_nodes))
        out.update(outcome=rec.get("outcome") or "UNFINISHED", report=record["deliverable"]["markdown"] if record else "",
                   repaired=bool(record and record["recovery"]), plan_kind=actual_plan.get("plan_kind"),
                   skill_graph_match=graph_match)
    except ModelError as e:
        out.update(outcome="MODEL_ERROR", error=str(e))
    out["seconds"] = round(time.time() - t0, 2)
    return out
