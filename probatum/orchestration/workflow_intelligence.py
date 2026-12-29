"""Deterministic workflow policy resolution and critical-path scheduling.

This module chooses execution controls from a validated plan and explicit task
signals. It never judges semantic truth, invents capabilities, or weakens the
assurance floor supplied by the task family / approved skill.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Callable
import os

from probatum.contracts.assurance import PROFILES, PROFILE_RANK
from probatum.orchestration.registry import REGISTRY

MAX_RUNTIME_PARALLELISM = 4


def _graph_metrics(plan: dict) -> dict:
    rows = {str(n["id"]): n for n in plan.get("nodes", [])}
    children: dict[str, list[str]] = defaultdict(list)
    for node_id, node in rows.items():
        for parent in node.get("depends_on", []):
            if str(parent) not in rows:
                raise ValueError(f"workflow graph references unknown dependency: {parent}")
            children[str(parent)].append(node_id)

    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def depth(node_id: str) -> int:
        if node_id in memo:
            return memo[node_id]
        if node_id in visiting:
            raise ValueError("workflow graph contains a cycle")
        visiting.add(node_id)
        value = 1 + max((depth(child) for child in children[node_id]), default=0)
        visiting.remove(node_id)
        memo[node_id] = value
        return value

    for node_id in rows:
        depth(node_id)
    return {
        "node_count": len(rows),
        "edge_count": sum(len(n.get("depends_on", [])) for n in rows.values()),
        "critical_path_nodes": max(memo.values(), default=0),
        "max_out_degree": max((len(x) for x in children.values()), default=0),
        "parallel_candidate_count": sum(
            1 for n in rows.values()
            if REGISTRY.get(str(n["capability_id"])).supports_parallel
            and REGISTRY.get(str(n["capability_id"])).side_effect_level == "NONE"
        ),
        "risk_classes": sorted({REGISTRY.get(str(n["capability_id"])).risk_class.upper() for n in rows.values()}),
        "side_effect_levels": sorted({REGISTRY.get(str(n["capability_id"])).side_effect_level.upper() for n in rows.values()}),
    }


def resolve_workflow_intelligence(task_spec: dict, plan: dict, context_sufficiency: dict | None = None,
                                  assurance_floor: str | None = None) -> dict:
    """Produce a transparent, monotonic policy for a workflow.

    Assurance can be elevated by explicit user requests, high task complexity,
    elevated registered capability risk, or context uncertainty. It is never
    silently lowered below the supplied floor or the plan's requested profile.
    """
    spec = task_spec or {}
    context = context_sufficiency or {}
    metrics = _graph_metrics(plan)
    requested = str(plan.get("assurance_profile", "STANDARD")).upper()
    floor = str(assurance_floor or requested).upper()
    if requested not in PROFILE_RANK or floor not in PROFILE_RANK:
        raise ValueError("workflow assurance profile is not registered")

    brief = " ".join(str(spec.get(k, "")) for k in ("brief", "original_request", "execution_brief")).lower()
    criteria = spec.get("criteria", spec.get("requirements", [])) or []
    deliverables = spec.get("required_deliverables", []) or []
    mandatory_criteria = sum(1 for c in criteria if not isinstance(c, dict) or c.get("mandatory", True))
    signals: list[dict] = []
    proposed = max(requested, floor, key=lambda x: PROFILE_RANK[x])

    strict_terms = ("high confidence", "security audit", "production readiness audit",
                    "adversarial review", "independent verification", "critical assessment")
    matched_terms = [term for term in strict_terms if term in brief]
    if matched_terms:
        signals.append({"code": "EXPLICIT_HIGH_ASSURANCE_REQUEST", "evidence": matched_terms})
        proposed = "STRICT"

    if (metrics["node_count"] >= 10 or metrics["critical_path_nodes"] >= 6
            or mandatory_criteria >= 5 or len(deliverables) >= 3):
        signals.append({"code": "HIGH_WORKFLOW_COMPLEXITY", "evidence": {
            "node_count": metrics["node_count"], "critical_path_nodes": metrics["critical_path_nodes"],
            "mandatory_criteria": mandatory_criteria, "deliverables": len(deliverables)}})
        proposed = "STRICT"
    elif mandatory_criteria >= 3 or len(deliverables) >= 2 or metrics["node_count"] >= 8:
        signals.append({"code": "MODERATE_WORKFLOW_COMPLEXITY", "evidence": {
            "mandatory_criteria": mandatory_criteria, "deliverables": len(deliverables),
            "node_count": metrics["node_count"]}})

    if any(x in metrics["risk_classes"] for x in ("HIGH", "CRITICAL")):
        signals.append({"code": "ELEVATED_CAPABILITY_RISK", "evidence": metrics["risk_classes"]})
        proposed = "STRICT"
    elif "MEDIUM" in metrics["risk_classes"]:
        signals.append({"code": "MEDIUM_CAPABILITY_RISK", "evidence": metrics["risk_classes"]})

    context_status = str(context.get("status", "NOT_ASSESSED")).upper()
    unmatched = list(context.get("unmatched_mandatory_criteria", []) or [])
    if context_status in {"REVIEW_REQUIRED", "INSUFFICIENT", "UNKNOWN", "UNAVAILABLE"} or unmatched:
        signals.append({"code": "CONTEXT_UNCERTAINTY", "evidence": {
            "status": context_status, "unmatched_mandatory_criteria": unmatched[:20]}})
        proposed = "STRICT"

    # Explicit STRICT is always preserved. Lower profiles cannot override the floor.
    effective = max((requested, floor, proposed), key=lambda x: PROFILE_RANK[x])
    if effective != requested:
        signals.append({"code": "ASSURANCE_ELEVATED", "evidence": {"from": requested, "to": effective}})

    # Concurrency is constrained by complexity and uncertainty. Actual batch
    # selection further filters by capability idempotency, side effects and model support.
    uncertain = any(x["code"] == "CONTEXT_UNCERTAINTY" for x in signals)
    elevated_risk = any(x["code"] == "ELEVATED_CAPABILITY_RISK" for x in signals)
    if uncertain or elevated_risk:
        max_parallel = 1
        concurrency_reason = "uncertain context or elevated capability risk favors serial execution"
    elif effective == "STRICT":
        max_parallel = 2
        concurrency_reason = "strict assurance uses conservative bounded parallelism"
    elif metrics["node_count"] >= 8 or mandatory_criteria >= 3:
        max_parallel = 3
        concurrency_reason = "moderate/complex workflow uses bounded parallelism"
    else:
        max_parallel = 2
        concurrency_reason = "standard workflow uses conservative parallelism"
    try:
        configured_parallelism = int(os.getenv("PROBATUM_TASK_MAX_PARALLELISM", "1"))
    except ValueError:
        configured_parallelism = 1
    configured_parallelism = max(1, min(MAX_RUNTIME_PARALLELISM, configured_parallelism))
    max_parallel = max(1, min(MAX_RUNTIME_PARALLELISM, configured_parallelism, max_parallel))

    return {
        "schema_version": "1.0",
        "policy_id": "ADAPTIVE_WORKFLOW_INTELLIGENCE_V1",
        "resolved": True,
        "assurance": {
            "requested_profile": requested,
            "assurance_floor": floor,
            "effective_profile": effective,
            "required_gates": sorted(PROFILES[effective]["required_gates"]),
            "blind_required": bool(PROFILES[effective]["blind_required"]),
            "monotonic_policy": "PROFILE_MAY_ESCALATE_BUT_NEVER_BE_LOWERED_BY_WORKFLOW_HEURISTICS",
        },
        "complexity": metrics,
        "context": {"status": context_status, "unmatched_mandatory_criteria": unmatched[:20]},
        "execution": {
            "max_parallel_nodes": max_parallel,
            "max_attempts": int(plan.get("max_attempts", 3)),
            "max_nodes": int(plan.get("max_nodes", 32)),
            "retry_policy": "CAPABILITY_BOUNDED_AND_FAILURE_CLASSIFIED",
            "parallel_policy": "ONLY_REGISTERED_PARALLEL_SAFE_SIDE_EFFECT_FREE_CAPABILITIES; MODEL_ADAPTER_MUST_SUPPORT_CONCURRENCY",
            "concurrency_reason": concurrency_reason,
        },
        "signals": signals,
        "limitations": [
            "This policy uses deterministic task, graph, capability metadata and context status signals; it does not establish semantic correctness.",
            "Concurrency is an upper bound. Runtime capability and model-adapter checks may reduce actual parallelism.",
        ],
    }


def _critical_path_scores(plan: dict) -> dict[str, int]:
    rows = {str(n["id"]): n for n in plan.get("nodes", [])}
    children: dict[str, list[str]] = defaultdict(list)
    for node_id, node in rows.items():
        for parent in node.get("depends_on", []):
            children[str(parent)].append(node_id)
    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def score(node_id: str) -> int:
        if node_id in visiting:
            raise ValueError("workflow graph contains a cycle")
        if node_id not in memo:
            visiting.add(node_id)
            memo[node_id] = 1 + max((score(child) for child in children[node_id]), default=0)
            visiting.remove(node_id)
        return memo[node_id]

    for node_id in rows:
        score(node_id)
    return memo


def select_execution_batch(plan: dict, ready_nodes: list[dict], eligible: Callable[[dict], bool]) -> tuple[list[dict], dict]:
    """Select the most schedule-critical ready nodes deterministically."""
    if not ready_nodes:
        return [], {"status": "NO_READY_NODES", "selected_node_ids": [], "deferred_node_ids": []}
    scores = _critical_path_scores(plan)
    ranked = sorted(ready_nodes, key=lambda n: (
        -scores.get(str(n["id"]), 1),
        not bool(n.get("required", True)),
        str(n["id"]),
    ))
    policy = plan.get("workflow_intelligence", {}).get("execution", {})
    limit = max(1, min(MAX_RUNTIME_PARALLELISM, int(policy.get("max_parallel_nodes", plan.get("max_parallel_nodes", 1)))))
    # Do not let a lower-priority parallel-safe node continually leapfrog the
    # highest-priority critical-path node. If the critical node cannot share a
    # wave, run it alone; otherwise fill the bounded wave with eligible peers.
    eligibility = {str(n["id"]): bool(eligible(n)) for n in ranked}
    if not eligibility[str(ranked[0]["id"])]:
        selected = ranked[:1]
        mode = ("CRITICAL_PATH_PRIORITY_SERIAL" if any(eligibility.values())
                else "CRITICAL_PATH_SERIAL_FALLBACK")
    else:
        parallel = [n for n in ranked if eligibility[str(n["id"])] ]
        selected = parallel[:limit]
        mode = "CRITICAL_PATH_BOUNDED_PARALLEL" if len(selected) > 1 else "CRITICAL_PATH_SINGLE"
    selected_ids = {str(n["id"]) for n in selected}
    decision = {
        "status": "SELECTED",
        "mode": mode,
        "max_parallel_nodes": limit,
        "selected_node_ids": [str(n["id"]) for n in selected],
        "deferred_node_ids": [str(n["id"]) for n in ranked if str(n["id"]) not in selected_ids],
        "critical_path_scores": {str(n["id"]): scores.get(str(n["id"]), 1) for n in ranked},
        "policy": "LONGEST_REMAINING_DEPENDENCY_PATH_FIRST; STABLE_ID_TIE_BREAK; NO_SIDE_EFFECTING_PARALLELISM",
    }
    return selected, decision


def validate_workflow_intelligence(plan: dict) -> None:
    """Validate persisted adaptive policy against the plan fields it governs."""
    policy = plan.get("workflow_intelligence")
    if policy is None:
        return  # compatibility for direct build_plan() callers and archived plans
    if not isinstance(policy, dict) or policy.get("schema_version") != "1.0":
        raise ValueError("workflow intelligence policy has an unsupported schema")
    if policy.get("policy_id") != "ADAPTIVE_WORKFLOW_INTELLIGENCE_V1" or policy.get("resolved") is not True:
        raise ValueError("workflow intelligence policy is not a resolved registered policy")
    assurance = policy.get("assurance") or {}
    requested = str(assurance.get("requested_profile", "")).upper()
    floor = str(assurance.get("assurance_floor", "")).upper()
    effective = str(assurance.get("effective_profile", "")).upper()
    if any(x not in PROFILE_RANK for x in (requested, floor, effective)):
        raise ValueError("workflow intelligence policy references an unknown assurance profile")
    required = max((requested, floor), key=lambda x: PROFILE_RANK[x])
    if PROFILE_RANK[effective] < PROFILE_RANK[required]:
        raise ValueError("workflow intelligence policy weakens its requested profile or assurance floor")
    strict_signals = {"EXPLICIT_HIGH_ASSURANCE_REQUEST", "HIGH_WORKFLOW_COMPLEXITY",
                      "ELEVATED_CAPABILITY_RISK", "CONTEXT_UNCERTAINTY"}
    observed_signals = {str(x.get("code")) for x in policy.get("signals", []) if isinstance(x, dict)}
    if observed_signals & strict_signals and effective != "STRICT":
        raise ValueError("workflow intelligence policy must remain STRICT for its recorded escalation signals")
    expected_metrics = _graph_metrics(plan)
    recorded_metrics = policy.get("complexity") or {}
    for key in ("node_count", "edge_count", "critical_path_nodes", "risk_classes", "side_effect_levels"):
        if recorded_metrics.get(key) != expected_metrics.get(key):
            raise ValueError(f"workflow intelligence complexity metric mismatch: {key}")
    if plan.get("assurance_profile") != effective:
        raise ValueError("plan assurance profile does not match resolved workflow policy")
    expected_gates = sorted(PROFILES[effective]["required_gates"])
    if sorted(assurance.get("required_gates", [])) != expected_gates:
        raise ValueError("workflow intelligence assurance gates do not match the registered profile")
    if bool(assurance.get("blind_required")) != bool(PROFILES[effective]["blind_required"]):
        raise ValueError("workflow intelligence blind-review requirement does not match the registered profile")
    execution = policy.get("execution") or {}
    parallel = execution.get("max_parallel_nodes")
    if not isinstance(parallel, int) or parallel < 1 or parallel > MAX_RUNTIME_PARALLELISM:
        raise ValueError("workflow intelligence parallelism is outside the runtime safety bound")
    if plan.get("max_parallel_nodes") != parallel:
        raise ValueError("plan parallelism does not match resolved workflow policy")
    if execution.get("max_attempts") != plan.get("max_attempts") or execution.get("max_nodes") != plan.get("max_nodes"):
        raise ValueError("workflow intelligence execution budgets do not match plan limits")
