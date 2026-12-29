"""Dependency-aware recovery analysis for failed workflow nodes."""
from __future__ import annotations


def dependency_recovery_plan(plan: dict, failed_node_id: str, decision: dict) -> dict:
    """Explain which work is retryable, blocked, or preserved after a node failure.

    This function is advisory and does not mutate the persisted DAG. The
    orchestrator remains the sole owner of state transitions and artifact writes.
    """
    rows = {str(n["id"]): n for n in plan.get("nodes", [])}
    if failed_node_id not in rows:
        raise ValueError(f"failed node is not present in workflow plan: {failed_node_id}")
    children: dict[str, set[str]] = {node_id: set() for node_id in rows}
    for node_id, node in rows.items():
        for dependency in node.get("depends_on", []):
            dependency = str(dependency)
            if dependency not in rows:
                raise ValueError(f"workflow plan references unknown dependency: {dependency}")
            children[dependency].add(node_id)

    descendants: set[str] = set()
    pending = list(children[failed_node_id])
    while pending:
        current = pending.pop()
        if current in descendants:
            continue
        descendants.add(current)
        pending.extend(children[current])

    retry_action = str(decision.get("action", "FAIL_PERMANENT"))
    retryable = retry_action == "RETRY_BOUNDED"
    operator_required = retry_action in {
        "CONFIGURATION_REQUIRED", "ESCALATE_RETRY_EXHAUSTED", "FAIL_PERMANENT"
    }
    affected = sorted(descendants)
    preserved = sorted(
        node_id for node_id, node in rows.items()
        if node_id != failed_node_id and node_id not in descendants and node.get("status") == "SUCCEEDED"
    )
    blocked_descendants = sorted(
        node_id for node_id in descendants
        if rows[node_id].get("status") in {"PENDING", "READY", "FAILED_RETRYABLE"}
    )
    return {
        "schema_version": "1.0",
        "failed_node_id": failed_node_id,
        "failure_category": decision.get("category", "UNKNOWN"),
        "recovery_action": retry_action,
        "recommended_strategy": "RETRY_FAILED_NODE_ONLY" if retryable else "WAIT_FOR_REMEDIATION_OR_TERMINALIZE",
        "retry_node_ids": [failed_node_id] if retryable else [],
        "dependent_node_ids": affected,
        "blocked_dependent_node_ids": blocked_descendants,
        "preserved_successful_node_ids": preserved,
        "operator_intervention_required": operator_required,
        "retry_exhausted": bool(decision.get("exhausted", False)),
        "invariants": [
            "Successful nodes outside the failed node dependency closure are preserved.",
            "A retry does not replay successful prerequisites or independent branches.",
            "Dependent nodes cannot run until their prerequisites have succeeded.",
            "This analysis does not authorize external side effects or mutate task state.",
        ],
    }
