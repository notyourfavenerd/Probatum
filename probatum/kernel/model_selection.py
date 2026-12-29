"""Deterministic task complexity and model-tier selection.

The policy never makes an extra model call. It assigns optional low-cost routes
only to bounded, low-risk operations; final deliverables and assurance remain
on the configured standard/evaluation models.
"""
from __future__ import annotations

import re
from typing import Any

HIGH_RISK_TERMS = (
    "medical", "diagnosis", "treatment", "legal advice", "lawsuit", "tax advice",
    "investment advice", "invest money", "financial transaction", "payment",
    "transfer funds", "buy shares", "sell shares", "security audit", "vulnerability",
    "exploit", "security", "credential", "password", "private key", "personal data",
    "sensitive data", "safety critical", "emergency", "delete account",
    "send email", "publish", "post publicly", "purchase", "deploy to production",
    "production migration", "deploy", "external action", "grant access", "revoke access",
)

FAST_CAPABILITIES = frozenset({"outline_planner"})
COMPLEXITY_TERMS = ("comprehensive", "in-depth", "in depth", "step-by-step", "step by step",
                    "detailed", "multi-part", "multi part", "compare", "comparative",
                    "evaluate", "audit", "architecture", "thorough", "systematic",
                    "end-to-end", "end to end")


def _spec_text(spec: dict[str, Any] | None) -> str:
    spec = spec if isinstance(spec, dict) else {}
    values = [spec.get("brief", ""), spec.get("execution_brief", ""),
              spec.get("desired_outcome", "")]
    for key in ("criteria", "requirements", "required_deliverables", "must_preserve", "constraints"):
        value = spec.get(key, [])
        if isinstance(value, dict):
            values.extend(f"{k} {v}" for k, v in value.items())
        elif isinstance(value, (list, tuple)):
            for item in value:
                values.append(item.get("text", "") if isinstance(item, dict) else str(item))
        elif value:
            values.append(str(value))
    return " ".join(str(x) for x in values if x).lower()[:20000]


def is_high_risk_request(value: str | dict[str, Any] | None) -> bool:
    text = _spec_text(value) if isinstance(value, dict) else str(value or "").lower()
    return any(term in text for term in HIGH_RISK_TERMS)


def classify_task_complexity(spec: dict[str, Any] | None, *, source_count: int = 0,
                             source_chars: int = 0) -> dict[str, Any]:
    """Classify a task with local metadata only; no LLM call is made."""
    spec = spec if isinstance(spec, dict) else {}
    criteria = spec.get("criteria", spec.get("requirements", [])) or []
    deliverables = spec.get("required_deliverables", []) or []
    if isinstance(criteria, dict):
        criteria_count = len(criteria)
    elif isinstance(criteria, (list, tuple)):
        criteria_count = len(criteria)
    else:
        criteria_count = 0
    deliverable_count = len(deliverables) if isinstance(deliverables, (list, tuple)) else 0
    brief = str(spec.get("execution_brief") or spec.get("brief") or spec.get("desired_outcome") or "")
    if is_high_risk_request(spec):
        level, reasons = "HIGH_RISK", ["the request contains a high-impact or sensitive action/topic"]
    else:
        reasons = []
        if criteria_count >= 5:
            reasons.append(f"{criteria_count} acceptance criteria")
        if deliverable_count >= 3:
            reasons.append(f"{deliverable_count} requested deliverables")
        if len(brief) >= 1800:
            reasons.append("long task brief")
        matched_terms = [term for term in COMPLEXITY_TERMS if term in brief.lower()]
        if matched_terms:
            reasons.append("complexity signals: " + ", ".join(matched_terms[:4]))
        if source_count >= 12 or source_chars >= 100_000:
            reasons.append("large source collection")
        if reasons:
            level = "COMPLEX"
        elif criteria_count >= 3 or deliverable_count >= 2 or source_count >= 5 or source_chars >= 30_000 or matched_terms:
            level, reasons = "STANDARD", reasons or ["multiple requirements or a moderate source collection"]
        else:
            level, reasons = "SIMPLE", ["bounded request with a small requirement/source footprint"]
    return {"level": level, "reasons": reasons, "criteria_count": criteria_count,
            "deliverable_count": deliverable_count, "source_count": max(0, int(source_count)),
            "source_chars": max(0, int(source_chars)), "method": "DETERMINISTIC_METADATA_HEURISTIC"}


def assign_model_tiers(plan: dict, spec: dict[str, Any] | None, *, fast_available: bool,
                       source_count: int = 0, source_chars: int = 0) -> dict:
    """Annotate plan nodes with explainable FAST/STANDARD model assignments."""
    family = str(plan.get("task_family") or (spec or {}).get("task_family") or "research_report")
    assurance = str(plan.get("assurance_profile") or "STANDARD").upper()
    complexity = classify_task_complexity(spec, source_count=source_count, source_chars=source_chars)
    selections = []
    for node in plan.get("nodes", []):
        capability = str(node.get("capability_id", ""))
        eligible = (fast_available and capability in FAST_CAPABILITIES
                    and family in {"research_report", "structured_document_analysis"}
                    and assurance != "STRICT" and complexity["level"] != "HIGH_RISK"
                    and not is_high_risk_request(spec))
        tier = "FAST" if eligible else "STANDARD"
        if not fast_available:
            reason = "no optional FAST model is configured; standard model retained"
        elif eligible:
            reason = "outline is a bounded structuring step over already-verified findings"
        elif capability in FAST_CAPABILITIES and (assurance == "STRICT" or complexity["level"] == "HIGH_RISK" or is_high_risk_request(spec)):
            reason = "higher-assurance or high-impact task; standard model retained"
        elif capability in FAST_CAPABILITIES:
            reason = "capability is outside the low-risk fast-route policy"
        else:
            reason = "evidence extraction, final writing, transformation or reasoning stays on the standard model"
        node["model_tier"] = tier
        node["model_tier_reason"] = reason
        selections.append({"node_id": node.get("id"), "capability_id": capability,
                           "tier": tier, "reason": reason})
    result = {"policy": "DETERMINISTIC_MODEL_SELECTION_V1", "fast_model_configured": bool(fast_available),
              "complexity": complexity, "nodes": selections,
              "quality_boundary": "Final deliverables, evidence extraction and assurance are not routed to FAST."}
    plan["model_selection"] = result
    plan["task_complexity"] = complexity
    return result
