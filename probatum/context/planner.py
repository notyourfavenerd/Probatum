"""Deterministic context planning from confirmed intent and registered contracts.

This planner creates requirements, not facts. It cannot grant access: project,
prior-task and memory records must already have been imported through the
owner-authorized retrieval services before they can appear in a context packet.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import re

from probatum.contracts.domain import ContextRequirement, ContextRequirementSet
from probatum.contracts.intent import IntentContract
from probatum.kernel.task_families import TASK_FAMILIES, classify_task

DEFAULT_CONTEXT_BUDGET_CHARS = 120_000
MAX_CONTEXT_BUDGET_CHARS = 500_000


def _source_types_for_context_key(key: str, family_id: str) -> list[str]:
    key = key.lower()
    if family_id == "research_report" and ("source" in key or "supporting" in key or "web" in key):
        return ["web", "web_page", "web_snapshot", "web_snippet", "file", "pdf_page", "docx_paragraph", "pptx_slide", "memory"]
    if "structured_data" in key or key in {"csv", "tsv", "json", "jsonl"}:
        return ["file", "csv", "tsv", "json", "jsonl", "xlsx", "table_rows", "json_member", "jsonl_records", "spreadsheet_rows", "project_file"]
    if "document" in key or "source" in key or "file" in key:
        return ["file", "pdf_page", "docx_paragraph", "docx_table", "pptx_slide", "spreadsheet_rows", "text", "paragraph", "heading", "table", "project_file", "project_pdf_page"]
    if "code" in key:
        return ["file", "text", "project_file"]
    if "web" in key:
        return ["web", "web_page", "web_snapshot", "web_snippet"]
    if family_id == "research_report":
        return ["web", "web_page", "web_snapshot", "file", "pdf_page", "docx_paragraph", "pptx_slide"]
    return ["file", "pdf_page", "docx_paragraph", "docx_table", "pptx_slide", "spreadsheet_rows", "csv", "tsv", "json", "jsonl", "xlsx", "project_file", "project_pdf_page"]


class ContextPlanner:
    """Build a fully typed ContextRequirementSet from the current task boundary."""

    def __init__(self, max_total_chars: int | None = None):
        requested = max_total_chars or int(os.environ.get("PROBATUM_CONTEXT_BUDGET_CHARS", DEFAULT_CONTEXT_BUDGET_CHARS))
        self.max_total_chars = min(max(1, requested), MAX_CONTEXT_BUDGET_CHARS)

    def plan(self, task: dict, sources: list[dict], include_memory: bool = False,
             memory_scopes: list[str] | None = None) -> tuple[ContextRequirementSet, dict]:
        contract = IntentContract.model_validate(task["contract"])
        spec = task.get("spec") or {}
        skill = task.get("skill") or {}
        skill_manifest = skill.get("manifest") or {}
        pinned_family = skill_manifest.get("task_family")
        classification = (task.get("spec") or {}).get("task_family_classification")
        if pinned_family in TASK_FAMILIES:
            family_id = pinned_family
            family_reason = "pinned by approved skill manifest"
        elif classification and classification.get("family_id") in TASK_FAMILIES:
            family_id = classification["family_id"]
            family_reason = "existing deterministic task classification"
        else:
            decision = classify_task({"brief": contract.desired_outcome, "original_request": contract.original_request}, sources)
            family_id = decision["family_id"]
            family_reason = decision["reason"]
        family = TASK_FAMILIES[family_id]
        profile = skill_manifest.get("assurance_profile") or spec.get("assurance_profile_recommendation") or family.default_assurance_profile

        requirements: list[ContextRequirement] = [ContextRequirement(
            requirement_id="original_user_request", description="Immutable original request and the exact confirmed intent contract.",
            mandatory=True, accepted_source_types=["USER_REQUEST"], privacy_classification="INTERNAL",
            max_chars=min(12_000, self.max_total_chars), fallback_behavior="NEVER_REPLACE_ORIGINAL_REQUEST",
            provenance_required=True)]

        for criterion in contract.acceptance_criteria:
            requirements.append(ContextRequirement(
                requirement_id=f"intent:{criterion.id}", description=criterion.text,
                mandatory=criterion.mandatory, accepted_source_types=_source_types_for_context_key("supporting_sources", family_id),
                freshness_max_age_seconds=_freshness_seconds(contract.constraints),
                privacy_classification="CONFIDENTIAL", max_chars=min(60_000, self.max_total_chars),
                fallback_behavior="REQUEST_USER_INPUT" if criterion.mandatory else "REPORT_LIMITATION",
                provenance_required=True))

        # This kernel-owned, versioned input contract keeps context planning
        # independent from the orchestration implementation. A cross-layer test
        # proves it remains aligned with the executable capability registry.
        capability_contract = family.capability_contract()
        capability_id = family.extractor_capability
        capability_refs = [{
            "capability_id": capability_id,
            "version": capability_contract["version"],
            "required_context": capability_contract["required_context"],
            "required_input_artifact_kinds": capability_contract["required_input_artifact_kinds"],
            "optional_input_artifact_kinds": capability_contract["optional_input_artifact_kinds"],
            "tool_scopes": capability_contract["tool_scopes"],
            "risk_class": capability_contract["risk_class"],
            "side_effect_level": capability_contract["side_effect_level"],
            "manifest_schema_version": capability_contract["schema_version"],
        }]
        for key in capability_contract["required_context"]:
            requirements.append(ContextRequirement(
                requirement_id=f"capability:{capability_id}:{key}",
                description=f"Context required by registered capability {capability_id}: {key}.",
                mandatory=not (family_id == "research_report" and key == "usable_sources"),
                accepted_source_types=_source_types_for_context_key(key, family_id),
                freshness_max_age_seconds=_freshness_seconds(contract.constraints),
                privacy_classification="INTERNAL", max_chars=min(100_000, self.max_total_chars),
                fallback_behavior="REQUEST_USER_INPUT", provenance_required=True))

        skill_refs = []
        for item in skill_manifest.get("context_requirements", []):
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "supporting_source")[:80]
            req_id = "skill:" + re.sub(r"[^a-zA-Z0-9_.:-]", "_", kind)
            requirements.append(ContextRequirement(
                requirement_id=req_id, description=f"Approved skill input requirement: {kind}.",
                mandatory=bool(item.get("required", False)), accepted_source_types=_source_types_for_context_key(kind, family_id),
                privacy_classification="CONFIDENTIAL", max_chars=min(80_000, self.max_total_chars),
                fallback_behavior="REQUEST_USER_INPUT" if item.get("required") else "REPORT_LIMITATION",
                provenance_required=True))
            skill_refs.append({"kind": kind, "required": bool(item.get("required", False))})

        # The explicit source selection is represented separately from source contents.
        task_kinds = sorted({str(row.get("kind", "unknown")) for row in sources})
        if sources:
            requirements.append(ContextRequirement(
                requirement_id="explicit_task_sources", description="User-uploaded or explicitly imported task-local sources.",
                mandatory=family_id in {"structured_document_analysis", "software_project_review", "content_transformation", "structured_data_analysis"},
                accepted_source_types=task_kinds, privacy_classification="CONFIDENTIAL",
                max_chars=self.max_total_chars,
                fallback_behavior="REQUEST_USER_INPUT" if family_id != "research_report" else "REPORT_LIMITATION",
                provenance_required=True))
        if include_memory:
            requirements.append(ContextRequirement(
                requirement_id="authorized_memory", description="Memory explicitly selected by the user for this task.",
                mandatory=False, accepted_source_types=["memory"], privacy_classification="RESTRICTED",
                max_chars=min(30_000, self.max_total_chars), fallback_behavior="OMIT_AND_REPORT",
                provenance_required=True))
        # Project and prior-task sources can only be required after authorized retrieval
        # has imported the exact source into this task's source set.
        project_refs = sorted({str((row.get("metadata") or {}).get("source_provenance", {}).get("project_ref"))
                               for row in sources if (row.get("metadata") or {}).get("source_provenance", {}).get("project_ref")})
        prior_task_refs = sorted({str((row.get("metadata") or {}).get("source_provenance", {}).get("source_task_id"))
                                  for row in sources if (row.get("metadata") or {}).get("source_provenance", {}).get("source_task_id")})
        req_set = ContextRequirementSet(
            schema_version="2.0", requirement_set_id=f"{task['task_id']}:context-requirements:{contract.version}",
            task_id=task["task_id"], intent_contract_ref=contract.contract_id,
            intent_contract_version=contract.version, requirements=_dedupe_requirements(requirements),
            created_at=datetime.now(timezone.utc).isoformat(), task_family=family_id,
            assurance_profile=profile, capability_refs=capability_refs, skill_requirements=skill_refs,
            authorized_project_refs=project_refs, authorized_prior_task_refs=prior_task_refs,
            authorized_memory_scopes=(list(memory_scopes or []) if include_memory else []),
            max_total_chars=self.max_total_chars)
        evidence = {"task_family": family_id, "classification_reason": family_reason,
                    "capability_refs": capability_refs, "skill_requirements": skill_refs,
                    "authorized_project_refs": project_refs, "authorized_prior_task_refs": prior_task_refs,
                    "context_budget_chars": self.max_total_chars}
        return req_set, evidence


def _freshness_seconds(constraints: dict) -> int | None:
    value = constraints.get("freshness_max_age_seconds") or constraints.get("max_source_age_seconds")
    if value is None:
        return None
    try:
        return min(max(0, int(value)), 10 * 365 * 24 * 3600)
    except (TypeError, ValueError):
        return None


def _dedupe_requirements(items: list[ContextRequirement]) -> list[ContextRequirement]:
    out, seen = [], set()
    for item in items:
        if item.requirement_id in seen:
            continue
        out.append(item)
        seen.add(item.requirement_id)
    return out
