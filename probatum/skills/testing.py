"""Runs a draft workflow's generated tests through the real pipeline."""
from datetime import datetime, timezone

from pydantic import ValidationError

from probatum.contracts import Text
from probatum.harness.runner import run_platform


def run_tests(m: dict, producer, evaluator, fixture_sources: list[dict] | None = None,
              blind_evaluator=None) -> dict:
    results = []
    fixtures = {int(s["source_id"]): s for s in (fixture_sources or [])}
    for c in m["test_suite"]["cases"]:
        exp = c["expect"]
        case = dict(c)
        if "source_ids" in case:
            case["sources"] = [{"name": fixtures[sid]["ref"], **{k: fixtures[sid][k] for k in ("text", "kind", "trust_class", "extraction_status")}}
                               for sid in case["source_ids"] if sid in fixtures]
        if exp.get("rejected"):
            try:
                Text(text=c["request"])
                passed, detail = False, "an empty request was accepted"
            except ValidationError:
                passed, detail = True, "an empty request is rejected"
        else:
            r = run_platform(case, producer, evaluator, skill_manifest=m, blind_evaluator=blind_evaluator)
            graph_ok = bool(r.get("skill_graph_match", False))
            # No-source cases must stop before execution; that is the expected
            # safe behavior, not a failed graph replay.
            if "CONTEXT_INSUFFICIENT" in exp.get("outcome_in", []) and r.get("outcome") == "CONTEXT_INSUFFICIENT":
                graph_ok = True
            if "outcome_in" in exp:
                outcome_ok = r["outcome"] in exp["outcome_in"]
                passed = outcome_ok and graph_ok
                detail = f"outcome {r['outcome']}; skill graph {'executed' if graph_ok else 'did not match manifest'}"
            else:
                claim_removed = exp["report_lacks"].lower() not in r["report"].lower()
                passed = claim_removed and graph_ok
                detail = f"outcome {r['outcome']}; seeded claim {'removed' if claim_removed else 'still present'}; skill graph {'executed' if graph_ok else 'did not match manifest'}"
        results.append({"case": c["id"], "passed": passed, "detail": detail})
    return {"run_at": datetime.now(timezone.utc).isoformat(), "producer": getattr(producer, "identity", None),
            "evaluator": getattr(evaluator, "identity", None), "results": results}
