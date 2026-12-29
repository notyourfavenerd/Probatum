"""Intent-alignment coverage check, separate from prose quality review."""
from probatum.contracts import IntentContract


def check_alignment(contract_data: dict, review: dict) -> dict:
    contract = IntentContract.model_validate(contract_data)
    expected = {c.id: c for c in contract.acceptance_criteria}
    observed_rows = review.get("criteria", [])
    observed = {row.get("id"): row for row in observed_rows}
    duplicate_ids = len(observed) != len(observed_rows)
    missing = sorted(set(expected) - set(observed))
    unknown = sorted(cid for cid, row in observed.items() if cid in expected and row.get("verdict") == "UNCLEAR")
    failed = sorted(cid for cid, row in observed.items() if cid in expected and row.get("verdict") == "NOT_MET"
                    and expected[cid].mandatory)
    unexpected = sorted(set(observed) - set(expected))
    if duplicate_ids or missing or unknown:
        status = "UNKNOWN"
    elif failed:
        status = "FAIL"
    else:
        status = "PASS"
    return {"schema_version": "1.0", "check_id": "intent_alignment", "status": status,
            "expected_criteria": sorted(expected), "observed_criteria": sorted(observed),
            "missing_criteria": missing, "unclear_criteria": unknown,
            "mandatory_unmet_criteria": failed, "unexpected_criteria": unexpected,
            "duplicate_criteria": duplicate_ids,
            "method": "HYBRID", "scope": "checks criterion coverage and reviewer verdict mapping; semantic judgement remains the review model's responsibility"}
