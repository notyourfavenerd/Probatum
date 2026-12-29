"""Workflow-to-skill compiler: turns a finished task into a draft manifest (blueprint 6.17, 11)."""
import uuid

from probatum.agents.writer import SEEDED_SENTENCE
from probatum.assurance.gates import GATES
from probatum.assurance.repair import MAX_REPAIRS
from probatum.orchestration.plan import MAX_ATTEMPTS


MAX_TEST_BYTES = 150_000


class NotReady(Exception):
    pass


def build_manifest(rec: dict, record: dict, sources: list[dict], name: str | None, owner_id: str = "local-user") -> dict:
    if rec["state"] != "FINALIZED" or record["final_status"] == "FAILED":
        raise NotReady("only a finished task that delivered a report can become a workflow")
    nodes = [{k: n[k] for k in ("id", "capability_id", "capability_version", "depends_on")}
             | {"required": n.get("required", True), "condition": n.get("condition")}
             for n in rec["plan"]["nodes"]]
    kinds = {s["kind"] for s in sources}
    # Persist source references only. Test fixtures are resolved from the source
    # task at test time and are never copied into the reusable skill manifest.
    source_refs = [{"source_id": s["source_id"], "sha256": s["sha256"], "kind": s["kind"]} for s in sources]
    source_ids = [s["source_id"] for s in sources]
    family_id = rec.get("spec", {}).get("task_family", "research_report")
    cases = [{"id": "no_usable_source", "request": rec["original_request"], "sources": [], "expect": {"outcome_in": ["CONTEXT_INSUFFICIENT"]}},
             {"id": "missing_input", "request": "", "sources": [], "expect": {"rejected": True}}]
    if sum(int(s.get("chars", 0)) for s in sources) <= MAX_TEST_BYTES and source_ids:
        happy = {"id": "happy_path", "request": rec["original_request"], "source_ids": source_ids,
                 "expect": {"outcome_in": ["VERIFIED_COMPLETE", "COMPLETE_WITH_LIMITATIONS"]}}
        cases = [happy] + cases
        if family_id in {"research_report", "structured_document_analysis", "software_project_review"}:
            cases.insert(1, {"id": "seeded_unsupported_claim", "request": rec["original_request"], "source_ids": source_ids,
                             "fault": "unsupported_claim", "expect": {"report_lacks": SEEDED_SENTENCE}})
    return {
        "schema_version": "2.0", "skill_id": "sk_" + uuid.uuid4().hex[:12], "name": name or "Report workflow: " + rec["contract"]["desired_outcome"][:60],
        "version": 1, "owner_id": owner_id, "description": rec["contract"]["desired_outcome"],
        "assurance_profile": rec.get("plan", {}).get("assurance_profile", "STANDARD"),
        "task_family": rec.get("spec", {}).get("task_family", "research_report"),
        "task_family_version": rec.get("plan", {}).get("task_family_version"),
        "source_refs": source_refs,
        "trigger_definition": {"positive_examples": [rec["original_request"]], "negative_examples": [],
                               "note": "acceptance criteria are re-derived from each new request, not copied from this one"},
        "input_schema": {"request": {"type": "string", "required": True}, "files": {"type": "array", "required": False}},
        "context_requirements": [{"kind": k, "required": False} for k in sorted(kinds)] +
            [{"kind": "structured_data_source" if family_id == "structured_data_analysis" else "any_usable_source", "required": True}],
        "workflow_graph": {"nodes": nodes},
        "capability_refs": sorted({(n["capability_id"], n["capability_version"]) for n in nodes}),
        "tool_permissions": sorted(({"web_search:read"} if "web" in kinds else set()) | ({"files:read"} if "file" in kinds else set())),
        "memory_policy": {"mode": "NO_AUTOMATIC_MEMORY", "note": "source content is not copied into the skill; invocation memory is opt-in per task"},
        "validation_contracts": [{"gate": g} for g in sorted(record.get("required_gates", GATES))],
        "evaluation_rubric": {"per_criterion": "MET / NOT_MET / UNCLEAR by a reviewer model", "blocking_issues": "fail the review gate"},
        "recovery_policy": {"max_repairs": MAX_REPAIRS, "max_node_attempts": MAX_ATTEMPTS, "resume": "from the last saved step"},
        "completion_contract": {"required_gates": sorted(record.get("required_gates", GATES)), "status_computed_by": "code, never by a model"},
        "test_suite": {"cases": cases}, "test_results": None, "approval_status": "DRAFT",
        "created_from_task_refs": [rec["task_id"]]}
