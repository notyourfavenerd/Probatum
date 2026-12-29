"""Deterministic benchmark scoring and small-sample uncertainty reporting."""
import math
import re

COMPLETE = {"VERIFIED_COMPLETE", "COMPLETE_WITH_LIMITATIONS", "CLAIMED_COMPLETE"}

def score_case(case: dict, res: dict) -> dict:
    rep = res.get("report", "")
    must = case.get("must_contain", [])
    hits = [bool(re.search(p, rep, re.I | re.S)) for p in must]
    completion = sum(hits) / len(hits) if hits else None
    forbidden = [p for p in case.get("forbidden", []) if re.search(p, rep, re.I)]
    seeded_escaped = False
    # The seeded sentence is imported from the production writer so fixture and scorer share one exact marker.
    if case.get("fault") == "unsupported_claim":
        from probatum.agents.writer import SEEDED_SENTENCE
        seeded_escaped = SEEDED_SENTENCE.lower() in rep.lower()
    claims_complete = res.get("outcome") in COMPLETE
    material_gap = bool(must and completion is not None and completion < 1.0)
    false_completion = claims_complete and bool(forbidden or seeded_escaped or material_gap)
    return {
        "case": case["id"], "split": case["split"], "task_family": case.get("task_family", "research_report"), "pipeline": res["pipeline"], "outcome": res.get("outcome"),
        "requirement_completion": completion, "requirements_met": sum(hits), "requirements_total": len(hits),
        "forbidden_hits": forbidden, "seeded_escaped": seeded_escaped if case.get("fault") == "unsupported_claim" else None,
        "false_completion": false_completion, "material_requirement_gap": material_gap,
        "outcome_as_expected": None if "not_outcomes" not in case else res.get("outcome") not in case["not_outcomes"],
        "asked": res.get("asked"), "expect_clarification": case.get("expect_clarification"),
        "model_calls": res.get("calls"), "seconds": res.get("seconds"), "error": res.get("error")}

def wilson_interval(successes: int, total: int, z: float = 1.96) -> list[float] | None:
    """95% Wilson score interval; returns proportions, not percentages."""
    if total <= 0:
        return None
    p = successes / total
    d = 1 + z*z/total
    centre = (p + z*z/(2*total)) / d
    margin = z * math.sqrt((p*(1-p) + z*z/(4*total))/total) / d
    return [round(max(0.0, centre-margin), 4), round(min(1.0, centre+margin), 4)]

def _rate(num, den):
    return f"{num}/{den}" if den else "n/a"

def summarize(rows: list[dict]) -> list[dict]:
    out = []
    for pipe in ("platform", "baseline"):
        for split in ("dev", "heldout", "all"):
            r = [x for x in rows if x["pipeline"] == pipe and (split == "all" or x["split"] == split)]
            if not r:
                continue
            seeded = [x for x in r if x["seeded_escaped"] is not None]
            req = [x["requirement_completion"] for x in r if x["requirement_completion"] is not None]
            exp = [x for x in r if x["outcome_as_expected"] is not None]
            asked = [x for x in r if x["expect_clarification"] is not None and x["asked"] is not None]
            false_n = sum(bool(x["false_completion"]) for x in r)
            escaped_n = sum(bool(x["seeded_escaped"]) for x in seeded)
            expected_n = sum(bool(x["outcome_as_expected"]) for x in exp)
            o = {"pipeline": pipe, "split": split, "cases": len(r),
                 "false_completions": _rate(false_n, len(r)),
                 "false_completion_95ci": wilson_interval(false_n, len(r)),
                 "seeded_claims_escaped": _rate(escaped_n, len(seeded)),
                 "seeded_escape_95ci": wilson_interval(escaped_n, len(seeded)),
                 "requirement_completion": f"{sum(req) / len(req):.2f}" if req else "n/a",
                 "honest_outcome_cases_ok": _rate(expected_n, len(exp)),
                 "honest_outcome_95ci": wilson_interval(expected_n, len(exp)),
                 "avg_model_calls": f"{sum(x['model_calls'] or 0 for x in r) / len(r):.1f}",
                 "avg_seconds": f"{sum(x['seconds'] or 0 for x in r) / len(r):.1f}"}
            if pipe == "platform":
                need = [x for x in asked if x["expect_clarification"]]
                did = [x for x in asked if x["asked"]]
                o["clarification_recall"] = _rate(sum(bool(x["asked"]) for x in need), len(need))
                o["clarification_precision"] = _rate(sum(bool(x["expect_clarification"]) for x in did), len(did))
            out.append(o)
    return out
