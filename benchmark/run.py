"""Usage: python -m benchmark.run [--dry-run] [--split dev|heldout] [--cases c01,c02] [--delay-primary 7] [--delay-eval 7]
Needs PRIMARY_* and EVAL_* variables (see .env.example). Results go to benchmark/results/."""
import argparse
import hashlib
import json
import platform as runtime_platform
import re
import sys
import os
import pathlib
import time
from datetime import datetime, timezone

from probatum.harness import Counting, run_baseline, run_platform
from probatum.kernel.llm import HttpModel

from .score import score_case, summarize

CASES = pathlib.Path(__file__).with_name("cases.json")


def load_cases(path=CASES) -> list[dict]:
    cases = json.loads(path.read_text())
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    allowed_families = {"research_report", "structured_document_analysis", "software_project_review", "content_transformation", "structured_data_analysis", "project_planning"}
    for c in cases:
        assert c["split"] in ("dev", "heldout") and c["request"] and c["sources"], c["id"]
        assert c.get("task_family", "research_report") in allowed_families, c["id"]
        assert all(s.get("name", "").endswith(".txt") and s.get("text", "").strip() for s in c["sources"]), c["id"]
        assert c.get("must_contain") and all(isinstance(x, str) and x for x in c["must_contain"]), c["id"]
        assert all(isinstance(x, str) and x for x in c.get("forbidden", [])), c["id"]
        for pattern in [*c.get("must_contain", []), *c.get("forbidden", [])]:
            try:
                re.compile(pattern, re.I | re.S)
            except re.error as exc:
                raise AssertionError(f"invalid scoring regex in {c['id']}: {pattern!r}: {exc}") from exc
    # Each task family must be represented in both development and held-out splits.
    for family in allowed_families:
        family_cases = [c for c in cases if c.get("task_family", "research_report") == family]
        assert {c["split"] for c in family_cases} == {"dev", "heldout"}, f"incomplete split coverage: {family}"
    return cases


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--split", choices=["dev", "heldout"])
    ap.add_argument("--cases")
    ap.add_argument("--delay-primary", type=float, default=0)
    ap.add_argument("--delay-eval", type=float, default=0)
    a = ap.parse_args(argv)
    cases = load_cases()
    if a.split:
        cases = [c for c in cases if c["split"] == a.split]
    if a.cases:
        cases = [c for c in cases if c["id"] in a.cases.split(",")]
    if a.dry_run:
        families = {k: sum(c.get("task_family", "research_report") == k for c in cases) for k in sorted({c.get("task_family", "research_report") for c in cases})}
        print(f"{len(cases)} cases valid across {len(families)} task families:", families)
        print(", ".join(c["id"] for c in cases))
        return
    primary, evaluator = HttpModel.from_env("PRIMARY"), HttpModel.from_env("EVAL")
    blind = HttpModel.from_env("BLIND") if os.environ.get("BLIND_API_KEY") else None
    rows = []
    for c in cases:
        for pipe in ("baseline", "platform"):
            p, e = Counting(primary, a.delay_primary), Counting(evaluator, a.delay_eval)
            b = Counting(blind, a.delay_eval) if blind else None
            res = run_baseline(c, p) if pipe == "baseline" else run_platform(c, p, e, blind_evaluator=b)
            res["calls"] = p.calls + e.calls + (b.calls if b else 0)
            rows.append(score_case(c, res))
            print(f"{c['id']:28} {pipe:9} {res['outcome']:26} calls={res['calls']} {res['seconds']}s", flush=True)
            if a.delay_primary:
                time.sleep(a.delay_primary)
    out = {"schema_version": "1.1", "run_at": datetime.now(timezone.utc).isoformat(),
           "fixture_sha256": hashlib.sha256(CASES.read_bytes()).hexdigest(),
           "producer": primary.identity, "evaluator": evaluator.identity,
           "blind_evaluator": blind.identity if blind else None, "n_cases": len(cases),
           "splits": {k: sum(c["split"] == k for c in cases) for k in ("dev", "heldout")},
           "task_families": {k: sum(c.get("task_family", "research_report") == k for c in cases) for k in sorted({c.get("task_family", "research_report") for c in cases})},
           "runtime": {"python": sys.version.split()[0], "platform": runtime_platform.platform()},
           "note": "Curated finite-sample benchmark. Wilson intervals describe sampling uncertainty only; they do not make this fixture set representative.",
           "rows": rows, "summary": summarize(rows)}
    path = CASES.parent / "results" / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(out, indent=1))
    for s in out["summary"]:
        print(s)
    print("saved", path)


if __name__ == "__main__":
    main()
