"""Conservative multi-reviewer panel for claim-support judgments.

The panel never majority-votes. Disagreement is converted to INSUFFICIENT so
conflicting model judgments remain visible and cannot produce a false PASS.
"""
from __future__ import annotations

from probatum.kernel.llm import identity, independence
from probatum.verifiers.evidence import check_support


def check_support_panel(primary, secondary, markdown: str, findings: dict, round_no: int) -> dict:
    primary_result = check_support(primary, markdown, findings, round_no)
    primary_rows = {row["id"]: dict(row) for row in primary_result.get("statements", [])}
    primary_id = identity(primary)
    secondary_id = identity(secondary) if secondary is not None else None
    if secondary is None or secondary_id is None or primary_id is None or secondary_id == primary_id:
        primary_result["panel"] = {
            "status": "SINGLE_REVIEWER",
            "primary_reviewer": primary_id,
            "secondary_reviewer": secondary_id,
            "independence": "NOT_ESTABLISHED",
            "disagreement_count": 0,
            "note": "No distinct secondary evaluator was available; this is not independent agreement.",
        }
        return primary_result

    secondary_result = check_support(secondary, markdown, findings, round_no)
    secondary_rows = {row["id"]: dict(row) for row in secondary_result.get("statements", [])}
    combined = []
    disagreements = []
    for statement_id, primary_row in primary_rows.items():
        secondary_row = secondary_rows.get(statement_id)
        first = str(primary_row.get("verdict", "INSUFFICIENT"))
        second = str((secondary_row or {}).get("verdict", "INSUFFICIENT"))
        row = dict(primary_row)
        row["review_panel"] = {
            "primary_verdict": first,
            "secondary_verdict": second if secondary_row else "NO_VERDICT",
            "primary_reviewer": primary_id,
            "secondary_reviewer": secondary_id,
        }
        if secondary_row and first == second:
            row["verdict"] = first
            row["note"] = f"Both configured reviewers returned {first}; agreement is not proof of truth."
        else:
            row["verdict"] = "INSUFFICIENT"
            row["note"] = "Reviewer disagreement or missing secondary verdict; the claim remains unresolved."
            disagreements.append(statement_id)
        combined.append(row)

    level = independence(primary, secondary)
    return {
        "round": round_no,
        "evaluator": primary_id,
        "statements": combined,
        "panel": {
            "status": "DISAGREEMENT" if disagreements else "MODEL_AGREEMENT",
            "primary_reviewer": primary_id,
            "secondary_reviewer": secondary_id,
            "independence": level,
            "disagreement_count": len(disagreements),
            "disagreement_claim_ids": disagreements,
            "note": "Agreement between models is not proof; disagreement remains INSUFFICIENT and is not resolved by majority vote.",
        },
        "secondary_assessment": secondary_result,
    }
