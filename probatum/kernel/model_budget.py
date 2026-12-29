"""Deterministic, conservative per-task model-call and token forecasts.

The forecast is a planning aid, not a quote. It uses the reviewed execution
DAG, task-family assurance path, bounded source sizes and UTF-8 characters/4.
Actual provider usage remains authoritative whenever the provider reports it.
"""
from __future__ import annotations

import math
from typing import Any

from probatum.kernel.task_budget import configured_limits

SCHEMA_VERSION = "1.0"
EVIDENCE_FAMILIES = {"research_report", "structured_document_analysis", "software_project_review"}
TRANSFORMATION_FAMILY = "content_transformation"
MAX_EVIDENCE_SOURCE_CHARS = 8 * 1800
MAX_TRANSFORM_SOURCE_CHARS = 500_000


def _tokens(chars: int) -> int:
    return max(1, math.ceil(max(0, chars) / 4))


def _brief(spec: dict[str, Any]) -> str:
    return str(spec.get("execution_brief") or spec.get("brief") or spec.get("desired_outcome") or "")


def _source_chars(sources: list[dict], family: str) -> tuple[int, int]:
    usable = [s for s in sources if str(s.get("extraction_status", "READY")).upper() not in {"REVOKED", "FAILED", "OCR_REQUIRED"}]
    raw = sum(max(0, int(s.get("chars", s.get("length", 0)) or 0)) for s in usable)
    if family in EVIDENCE_FAMILIES:
        return min(raw, MAX_EVIDENCE_SOURCE_CHARS), len(usable)
    if family == TRANSFORMATION_FAMILY:
        return min(raw, MAX_TRANSFORM_SOURCE_CHARS), len(usable)
    if family == "structured_data_analysis":
        # The profiler is deterministic; only the compact profile and summary
        # are expected to reach the reviewer model.
        return min(raw, 12_000), len(usable)
    return min(raw, 8_000), len(usable)


def _node_estimate(capability_id: str, brief_chars: int, source_chars: int, source_count: int, family: str) -> dict:
    if capability_id in {"research_worker", "document_analysis_worker", "software_project_review_worker"}:
        in_chars, out_chars = 2_400 + brief_chars + source_chars, 6_000
    elif capability_id == "outline_planner":
        findings_chars = min(8_000, max(1_200, source_chars // 2))
        in_chars, out_chars = 2_000 + brief_chars + findings_chars, 3_000
    elif capability_id == "report_writer":
        findings_chars = min(12_000, max(2_000, source_chars // 2))
        in_chars, out_chars = 3_000 + brief_chars + findings_chars, 10_000
    elif capability_id == "content_transformation_worker":
        in_chars = 3_000 + brief_chars + source_chars
        out_chars = min(MAX_TRANSFORM_SOURCE_CHARS, max(2_000, int(source_chars * 1.1) + 2_000))
    elif capability_id == "project_planner":
        in_chars, out_chars = 3_000 + brief_chars, 8_000
    elif capability_id == "reasoning_worker":
        in_chars, out_chars = 2_500 + brief_chars, 6_000
    else:
        in_chars, out_chars = 2_500 + brief_chars + min(source_chars, 8_000), 4_000
    return {"name": capability_id, "estimated_input_tokens": _tokens(in_chars),
            "estimated_output_tokens": _tokens(out_chars), "source_count": source_count}


def estimate_model_budget(spec: dict, plan: dict, sources: list[dict] | None = None,
                          store=None, task_id: str | None = None,
                          options: dict | None = None,
                          model_capabilities: dict[str, bool] | None = None) -> dict:
    """Estimate likely model usage and a bounded runtime ceiling for one task.

    Required workflow nodes and assurance checks are included. Additional
    capacity is reserved for a limited number of retries and one repair cycle;
    no required validator/check is removed to meet the budget.
    """
    spec = spec if isinstance(spec, dict) else {}
    plan = plan if isinstance(plan, dict) else {}
    options = options if isinstance(options, dict) else {}
    model_capabilities = model_capabilities if isinstance(model_capabilities, dict) else {}
    sources = sources if isinstance(sources, list) else []
    family = str(plan.get("task_family") or spec.get("task_family") or "research_report")
    assurance_profile = str(plan.get("assurance_profile") or "STANDARD").upper()
    brief_chars = len(_brief(spec))
    source_chars, source_count = _source_chars(sources, family)

    stages: list[dict] = []
    model_nodes = []
    for node in plan.get("nodes", []) if isinstance(plan.get("nodes"), list) else []:
        cap_id = str(node.get("capability_id", ""))
        # The orchestration layer supplies reviewed capability metadata. Kernel
        # code deliberately does not import the orchestration registry.
        requires_model = model_capabilities.get(cap_id, node.get("requires_model", True))
        if not bool(requires_model):
            continue
        if node.get("required", True) is False:
            continue
        estimate = _node_estimate(cap_id, brief_chars, source_chars, source_count, family)
        estimate["model_tier"] = str(node.get("model_tier") or "STANDARD").upper()
        stages.append(estimate)
        model_nodes.append(node)

    assurance_calls = 0
    assurance_stages: list[tuple[str, int, int]] = []
    independent_evaluator = bool(options.get("independent_evaluator", True))
    blind_configured = bool(options.get("blind_evaluator_configured", False))
    panel_configured = bool(options.get("support_panel_configured", False))
    if family in EVIDENCE_FAMILIES:
        # The evidence controller runs reconciliation, claim-support review and
        # deliverable review. The support-panel call is additional only when a
        # separate panel model is actually configured.
        assurance_stages.extend([
            ("evidence reconciliation", 2_500 + min(source_count * 500, 4_000), 1_500),
            ("claim support review", 5_000 + min(source_chars, 8_000), 2_500),
            ("deliverable review", 5_000 + brief_chars, 2_500),
        ])
        if panel_configured:
            assurance_stages.append(("independent support panel", 4_000 + min(source_chars, 6_000), 2_000))
        blind_included = assurance_profile == "STRICT" and blind_configured
        if blind_included:
            assurance_stages.append(("blind review", 4_000 + min(source_chars, 8_000), 2_000))
        # At most one repair round is supported by the current assurance loop.
        repair_reserve_calls = 1 + 1 + (1 if panel_configured else 0) + 1 + (1 if blind_included else 0)
        repair_reserve_tokens = _tokens(12_000 + min(source_chars, 12_000)) + _tokens(5_000)
    else:
        # Structured-data analysis always attempts a family review. The other
        # family reviews are skipped when no independent evaluator exists.
        if family == "structured_data_analysis" or independent_evaluator:
            family_review_chars = source_chars * 2 if family == TRANSFORMATION_FAMILY else source_chars
            assurance_stages.append(("family assurance review", 8_000 + brief_chars + family_review_chars, 2_500))
        if assurance_profile == "STRICT" and blind_configured:
            assurance_stages.append(("blind review", 4_000 + brief_chars + min(source_chars, 8_000), 2_000))
        repair_reserve_calls = 1 if assurance_stages else 0
        repair_reserve_tokens = _tokens(4_000 + min(source_chars, 8_000)) if repair_reserve_calls else 0

    for name, in_chars, out_chars in assurance_stages:
        stages.append({"name": name, "estimated_input_tokens": _tokens(in_chars),
                       "estimated_output_tokens": _tokens(out_chars), "assurance": True})
        assurance_calls += 1

    expected_execution_calls = len(model_nodes) + assurance_calls
    retry_reserve_calls = min(3, len(model_nodes))
    reserve_calls = retry_reserve_calls + repair_reserve_calls
    execution_input = sum(x["estimated_input_tokens"] for x in stages)
    execution_output = sum(x["estimated_output_tokens"] for x in stages)
    execution_tokens = execution_input + execution_output
    slack_tokens = max(4_096, math.ceil(execution_tokens * 0.45))

    preflight_calls = int(store.task_budget_usage(task_id, "model_calls")) if store is not None and task_id else 0
    preflight_tokens = int(store.task_budget_usage(task_id, "model_tokens")) if store is not None and task_id else 0
    task_record = store.get(task_id) if store is not None and task_id else {}
    task_record = task_record or {}
    preflight_usage = (store.task_usage_summary(
        str(task_record.get("tenant_id") or f"tenant:{task_record.get('owner_id', 'local-user')}"),
        str(task_record.get("owner_id", "local-user")), task_id)
        if store is not None and task_id else {})
    preflight_input_tokens = int(preflight_usage.get("input_tokens", 0))
    preflight_output_tokens = int(preflight_usage.get("output_tokens", 0))
    preflight_unallocated_tokens = max(0, preflight_tokens - preflight_input_tokens - preflight_output_tokens)
    limits = configured_limits()
    recommended_calls = min(int(limits["model_calls"]), preflight_calls + expected_execution_calls + reserve_calls)
    recommended_tokens = min(int(limits["model_tokens"]), preflight_tokens + execution_tokens + slack_tokens)
    recommended_calls = max(preflight_calls, recommended_calls)
    recommended_tokens = max(preflight_tokens, recommended_tokens)

    within_call_ceiling = preflight_calls + expected_execution_calls <= int(limits["model_calls"])
    within_token_ceiling = preflight_tokens + execution_tokens <= int(limits["model_tokens"])
    budget_status = "WITHIN_CONFIGURED_CEILING" if within_call_ceiling and within_token_ceiling else "MAY_EXCEED_CONFIGURED_CEILING"
    expected_total_calls = preflight_calls + expected_execution_calls
    expected_total_tokens = preflight_tokens + execution_tokens

    return {
        "schema_version": SCHEMA_VERSION,
        "estimator": "DETERMINISTIC_PLAN_AND_BOUNDED_CONTEXT",
        "confidence": "ROUGH_ESTIMATE",
        "task_family": family,
        "budget_status": budget_status,
        "expected_model_calls": expected_total_calls,
        "expected_remaining_model_calls": expected_execution_calls,
        "reserved_retry_and_repair_calls": reserve_calls,
        "expected_input_tokens": preflight_input_tokens + execution_input,
        "expected_output_tokens": preflight_output_tokens + execution_output,
        "preflight_unallocated_tokens": preflight_unallocated_tokens,
        "expected_total_tokens": expected_total_tokens,
        "expected_remaining_input_tokens": execution_input,
        "expected_remaining_output_tokens": execution_output,
        "source_chars_considered": source_chars,
        "source_count_considered": source_count,
        "preflight_usage": {"model_calls": preflight_calls, "model_tokens": preflight_tokens,
                            "input_tokens": preflight_input_tokens,
                            "output_tokens": preflight_output_tokens,
                            "unallocated_tokens": preflight_unallocated_tokens},
        "runtime_limits": {"model_calls": recommended_calls, "model_tokens": recommended_tokens},
        "configured_limits": {"model_calls": int(limits["model_calls"]), "model_tokens": int(limits["model_tokens"])},
        "stages": stages,
        "method_note": "Input/output estimates use bounded character counts divided by four. Actual provider-reported usage takes precedence.",
        "quality_note": "Required execution nodes and assurance checks are retained. The reserve covers bounded retries and one repair round; it does not authorize skipping required checks.",
    }
