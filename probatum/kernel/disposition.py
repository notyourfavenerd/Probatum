"""Final status is computed by code, never by a model (blueprint 7.9).

PROPOSED rules: the blueprint names the statuses but not the mapping.
"""
from probatum.contracts import Check, IntentContract, IntentStatus, Outcome


def decide(contract: IntentContract, criteria: dict[str, Check],
           gates: dict[str, Check], required_gates: set[str],
           limitations: tuple[str, ...] = (), deliverable: bool = True,
           blocked: bool = False, cancelled: bool = False) -> Outcome:
    if cancelled:
        return Outcome.CANCELLED
    if blocked or contract.intent_status is not IntentStatus.CONFIRMED:
        return Outcome.BLOCKED
    if not deliverable:
        return Outcome.FAILED
    results = {c.id: criteria.get(c.id, Check.UNKNOWN) for c in contract.acceptance_criteria}
    mandatory = [results[c.id] for c in contract.acceptance_criteria if c.mandatory]
    # A missing gate result is UNKNOWN, never a pass.
    gate_results = [gates.get(g, Check.UNKNOWN) for g in required_gates]
    if Check.FAIL in mandatory:
        return Outcome.PARTIAL
    if Check.FAIL in gate_results or Check.UNKNOWN in gate_results + mandatory:
        return Outcome.REVIEW_REQUIRED
    if limitations or any(r is not Check.PASS for r in results.values()):
        return Outcome.COMPLETE_WITH_LIMITATIONS
    return Outcome.VERIFIED_COMPLETE
