"""Task compiler. It condenses a confirmed contract without losing provenance."""
from probatum.contracts import IntentContract
from probatum.contracts.domain import CompiledTaskSpecification


def compile_spec(rec: dict) -> dict:
    c = IntentContract.model_validate(rec["contract"])
    manifest = rec["manifest"]
    criteria = [x.model_dump() for x in c.acceptance_criteria]
    context_packet = rec.get("context_packet") or {}
    requirement_set = rec.get("context_requirement_set") or {}
    if context_packet:
        total_chars = int(context_packet.get("total_chars", 0))
        max_chars = int(context_packet.get("max_total_chars", 120_000))
        if total_chars < 0 or max_chars < 1 or total_chars > max_chars:
            raise ValueError("context packet exceeds its declared character budget")
        ranges = context_packet.get("source_ranges", [])
        for source_range in ranges:
            if int(source_range.get("char_start", 0)) < 0 or int(source_range.get("char_end", 0)) < int(source_range.get("char_start", 0)):
                raise ValueError("context packet contains an invalid source range")
        missing_mandatory = [x.get("requirement_id") for x in context_packet.get("requirement_mappings", [])
                             if x.get("mandatory") and x.get("status") == "NO_CANDIDATE"]
        if missing_mandatory:
            raise ValueError("context packet has unresolved mandatory requirements: " + ", ".join(missing_mandatory))
    payload = {
        "schema_version": "2.0", "task_spec_id": f"{rec['task_id']}:spec:{c.version}",
        "version": 1, "task_id": rec["task_id"], "intent_contract_ref": c.contract_id,
        "intent_contract_version": c.version,
        "execution_brief": c.desired_outcome,
        "brief": c.desired_outcome,
        "original_request": c.original_request,
        "requirements": criteria, "criteria": criteria,
        "constraints": dict(c.constraints), "must_preserve": list(c.must_preserve),
        "prohibited_actions": list(c.prohibited_actions),
        "required_deliverables": list(c.required_deliverables),
        "verification_expectations": list(c.verification_expectations),
        "authorized_tools": list(c.authorized_tools), "required_approvals": list(c.required_approvals),
        "assumptions": list(c.permitted_assumptions),
        "clarifications": list(c.clarification_answers or tuple(rec.get("answers", []))),
        "limitations": list(manifest["limitations"]),
        "context_requirements": list(manifest.get("context_coverage", {}).keys()),
        "context_requirement_set_ref": requirement_set.get("requirement_set_id"),
        "context_requirement_set_version": requirement_set.get("schema_version"),
        "context_packet_ref": context_packet.get("packet_id"),
        "context_packet_sha256": __import__("hashlib").sha256(__import__("json").dumps(context_packet, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest() if context_packet else None,
        "context_fidelity": {
            "task_family": requirement_set.get("task_family"),
            "assurance_profile": requirement_set.get("assurance_profile"),
            "max_total_chars": context_packet.get("max_total_chars"),
            "selected_total_chars": context_packet.get("total_chars"),
            "truncated_source_ids": context_packet.get("truncated_source_ids", []),
            "requirement_mappings": context_packet.get("requirement_mappings", []),
            "mandatory_requirements": [x.get("requirement_id") for x in requirement_set.get("requirements", []) if x.get("mandatory")],
            "unresolved_requirements": [],
            "mapping_policy": "DETERMINISTIC_SOURCE_TYPE_AND_SOURCE_ID_MATCH",
        },
        "fidelity_diff": {
            "preserved": [c.original_request, *c.must_preserve],
            "clarified": list(c.clarification_answers or tuple(rec.get("answers", []))),
            "added_by_permission": list(c.permitted_assumptions),
            "compressed_or_omitted": [],
            "unresolved": list(manifest["limitations"]),
        },
        "assurance_profile_recommendation": "STRICT" if c.required_approvals or c.prohibited_actions else "STANDARD",
    }
    return CompiledTaskSpecification.model_validate(payload).model_dump(mode="json")
