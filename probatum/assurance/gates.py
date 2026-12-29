"""Mandatory assurance gates and deterministic gate aggregation."""
from probatum.contracts import Check

GATES = {"quotes", "citations", "claim_support", "review", "alignment", "execution_audit", "blind", "evidence_reconciliation", "claim_uncertainty"}


def rid(base: str, r: int) -> str:
    return base if r == 1 and base in ("write", "check") else f"{base}_{r}"


def gate_results(check: dict, support: dict, review: dict, n_verified: int,
                 alignment: dict | None = None, audit: dict | None = None,
                 blind: dict | None = None, reconciliation: dict | None = None,
                 uncertainty_ledger: dict | None = None) -> dict:
    sts = support["statements"]
    verdicts = {s["verdict"] for s in sts}
    alignment = alignment or {"status": "UNKNOWN"}
    audit = audit or {"status": "UNKNOWN"}
    blind = blind or {"status": "UNKNOWN"}
    reconciliation = reconciliation or {"status": "UNKNOWN"}
    uncertainty_ledger = uncertainty_ledger or {"status": "UNKNOWN"}
    return {
        "quotes": Check.PASS if n_verified else Check.FAIL,
        "citations": Check.PASS if check["result"] == "PASS" else Check.FAIL,
        "claim_support": (Check.FAIL if "NOT_SUPPORTED" in verdicts else Check.UNKNOWN if (not sts or "INSUFFICIENT" in verdicts) else Check.PASS),
        "review": Check.FAIL if any(i["severity"] == "BLOCKING" for i in review["issues"]) else Check.PASS,
        "alignment": Check.PASS if alignment.get("status") == "PASS" else Check.FAIL if alignment.get("status") == "FAIL" else Check.UNKNOWN,
        "execution_audit": Check.PASS if audit.get("status") == "PASS" else Check.FAIL if audit.get("status") == "FAIL" else Check.UNKNOWN,
        "blind": Check.PASS if blind.get("status") == "PASS" else Check.FAIL if blind.get("status") == "FAIL" else Check.UNKNOWN,
        # A model-surfaced material discrepancy is never silently resolved. It
        # remains UNKNOWN until reviewed against the underlying source context.
        "evidence_reconciliation": (Check.PASS if reconciliation.get("status") in {"PASS", "NOT_APPLICABLE"}
                                     else Check.UNKNOWN),
        # A claim-level ledger fails on a cited source revocation or a model-
        # assessed unsupported claim; unresolved evidence remains UNKNOWN.
        "claim_uncertainty": (Check.PASS if uncertainty_ledger.get("status") in {"PASS", "PASS_WITH_LIMITATIONS"}
                              else Check.FAIL if uncertainty_ledger.get("status") == "FAIL"
                              else Check.UNKNOWN),
    }
