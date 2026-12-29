"""What the API shows about a workflow."""
from probatum.skills.validation import validate_manifest


def public_view(row: dict, active: bool) -> dict:
    m = row["manifest"]
    return {"id": row["id"], "name": row["name"], "description": m.get("description", ""), "status": row["status"], "active": active, "version": m["version"], "task_family": m.get("task_family", "research_report"),
            "task_family_version": m.get("task_family_version"), "capability_refs": m.get("capability_refs", []),
            "steps": [n["id"] for n in m["workflow_graph"]["nodes"]], "assurance_profile": m.get("assurance_profile", "STANDARD"), "tool_permissions": m["tool_permissions"],
            "trigger": m["trigger_definition"], "validation": validate_manifest(m), "tests": m["test_results"],
            "cases": [c["id"] for c in m["test_suite"]["cases"]]}
