"""Quality gates a draft workflow must pass before approval (blueprint 11.4)."""
from probatum.orchestration.plan import validate_plan, validate_family_plan
from probatum.orchestration.registry import CAPS

ALLOWED_TOOLS = {"web_search:read", "web_fetch:read", "files:read"}


REQUIRED = ["skill_id", "name", "version", "owner_id", "description", "trigger_definition", "input_schema",
            "context_requirements", "workflow_graph", "capability_refs", "tool_permissions", "memory_policy",
            "validation_contracts", "evaluation_rubric", "recovery_policy", "completion_contract", "test_suite",
            "approval_status", "created_from_task_refs"]


def validate_manifest(m: dict) -> dict:
    checks = []

    def add(cid, state, msg):
        checks.append({"check_id": cid, "pass_state": state, "message": msg})
    missing = [k for k in REQUIRED if k not in m]
    add("fields_complete", "FAIL" if missing else "PASS", ("missing: " + ", ".join(missing)) if missing else "all required fields present")
    refs = [tuple(r) for r in m.get("capability_refs", [])]
    bad = [r for r in refs if r[0] not in CAPS or CAPS[r[0]].version != r[1]]
    add("capabilities_registered", "FAIL" if bad or not refs else "PASS", f"unknown or outdated: {bad}" if bad else "every capability exists at the pinned version")
    try:
        family_id = m.get("task_family")
        family_version = m.get("task_family_version")
        graph = {"task_family": family_id, "task_family_version": family_version,
                 "max_parallel_nodes": 1, "nodes": m["workflow_graph"]["nodes"]}
        if family_id == "project_planning":
            graph["execution_mode"] = "PLAN_ONLY"
        validate_plan(graph)
        if family_id:
            validate_family_plan(graph)
        add("graph_valid", "PASS", "family-specific dependencies, capability pins and reviewed workflow topology are valid")
    except (ValueError, KeyError) as e:
        add("graph_valid", "FAIL", str(e))
    extra = set(m.get("tool_permissions", [])) - ALLOWED_TOOLS
    add("tool_scopes", "FAIL" if extra else "PASS", f"scopes not allowed: {sorted(extra)}" if extra else "read-only scopes only; no send, publish or delete")
    neg = m.get("trigger_definition", {}).get("negative_examples", [])
    add("negative_triggers", "PASS" if neg else "FAIL", f"{len(neg)} example(s) of requests this should NOT handle" if neg else "add at least one request this workflow should not handle")
    kinds = {c["id"] for c in m.get("test_suite", {}).get("cases", [])}
    family_id = m.get("task_family", "research_report")
    need = {"happy_path", "no_usable_source", "missing_input"}
    if family_id in {"research_report", "structured_document_analysis", "software_project_review"}:
        need.add("seeded_unsupported_claim")
    add("tests_defined", "PASS" if need <= kinds else "FAIL", "family-appropriate happy path, failure, missing source and missing input cases are covered" if need <= kinds else f"missing tests: {sorted(need - kinds)}")
    tr = m.get("test_results")
    state = "UNKNOWN" if tr is None else "PASS" if all(r["passed"] for r in tr["results"]) else "FAIL"
    add("tests_passed", state, "not run yet" if tr is None else f"{sum(r['passed'] for r in tr['results'])} of {len(tr['results'])} passed")
    states = {c["pass_state"] for c in checks}
    return {"checks": checks, "result": "PASS" if states == {"PASS"} else "FAIL" if "FAIL" in states else "INCOMPLETE"}
