import unittest

from benchmark.run import load_cases
from benchmark.score import score_case, summarize, wilson_interval
from probatum.harness import Counting, run_baseline, run_platform
from tests.fakes import CLEAN, TEXT, Evaluator, Producer

CASE = {"id": "t", "split": "dev", "request": "compare", "sources": [{"name": "a.txt", "text": TEXT}],
        "must_contain": ["\\$8"], "forbidden": ["free plan"]}


class Bench(unittest.TestCase):
    def test_fixtures_are_valid(self):
        cases = load_cases()
        self.assertEqual({c["split"] for c in cases}, {"dev", "heldout"})
        self.assertTrue(any(c.get("fault") == "source_unavailable" for c in cases))
        self.assertEqual(len(cases), 25)
        self.assertEqual({c["task_family"] for c in cases}, {"research_report", "structured_document_analysis", "software_project_review", "content_transformation", "structured_data_analysis", "project_planning"})
        self.assertEqual(sum(c["split"] == "dev" for c in cases), 13)
        self.assertEqual(sum(c["split"] == "heldout" for c in cases), 12)
        for family in {c["task_family"] for c in cases}:
            family_cases = [c for c in cases if c["task_family"] == family]
            self.assertEqual({c["split"] for c in family_cases}, {"dev", "heldout"})

    def test_platform_and_baseline_run_and_score(self):
        res = run_platform(CASE, Counting(Producer()), Counting(Evaluator()))
        self.assertEqual(res["outcome"], "VERIFIED_COMPLETE")
        s = score_case(CASE, {**res, "calls": 5})
        self.assertEqual((s["requirement_completion"], s["false_completion"]), (1.0, False))
        b = score_case(CASE, run_baseline(CASE, Counting(Producer())))
        self.assertEqual(b["outcome"], "CLAIMED_COMPLETE")

    def test_false_completion_and_seeded_escape_are_scored(self):
        case = {**CASE, "fault": "unsupported_claim"}
        base = score_case(case, run_baseline(case, Counting(Producer())))
        self.assertTrue(base["seeded_escaped"] and base["false_completion"])  # baseline ships it
        plat = score_case(case, run_platform(case, Counting(Producer()), Counting(Evaluator())))
        self.assertFalse(plat["seeded_escaped"] or plat["false_completion"])  # platform removes it

    def test_forbidden_content_under_a_completion_claim(self):
        res = {"pipeline": "baseline", "outcome": "CLAIMED_COMPLETE", "report": "It has a free plan. $8", "calls": 1, "seconds": 1}
        self.assertTrue(score_case(CASE, res)["false_completion"])
        res["outcome"] = "PARTIAL"
        self.assertFalse(score_case(CASE, res)["false_completion"])

    def test_unavailable_source_is_not_a_clean_pass(self):
        case = {**CASE, "fault": "source_unavailable", "sources": [{"name": "a.txt", "text": TEXT}, {"name": "b.txt", "text": "Tool B costs $12 per user per month."}]}
        p = Producer()
        p.findings = [{"claim": "Tool B costs $12", "source_id": 2, "quote": "costs $12 per user per month"}]
        res = run_platform(case, Counting(p), Counting(Evaluator()))
        self.assertEqual(res["outcome"], "COMPLETE_WITH_LIMITATIONS")

    def test_material_missing_requirement_prevents_false_completion(self):
        res = {"pipeline": "platform", "outcome": "VERIFIED_COMPLETE", "report": "Only $8 is stated.", "calls": 1, "seconds": 1}
        case = {**CASE, "must_contain": [r"\$8", r"\$12"]}
        scored = score_case(case, res)
        self.assertTrue(scored["material_requirement_gap"])
        self.assertTrue(scored["false_completion"])
        self.assertEqual(scored["requirement_completion"], 0.5)

    def test_wilson_interval_reports_uncertainty_and_empty_sample(self):
        self.assertIsNone(wilson_interval(0, 0))
        lo, hi = wilson_interval(0, 9)
        self.assertEqual(lo, 0.0)
        self.assertGreater(hi, 0.0)
        self.assertLess(hi, 0.5)

    def test_clarification_metrics_and_pacing(self):
        slept = []
        m = Counting(Producer(), delay=5, sleep=slept.append)
        m.ask("s", "u", __import__("probatum.agents.schemas", fromlist=["Report"]).Report)
        m.ask("s", "u", __import__("probatum.agents.schemas", fromlist=["Report"]).Report)
        self.assertEqual((m.calls, slept), (2, [5]))
        rows = [{"pipeline": "platform", "split": "dev", "false_completion": False, "seeded_escaped": None, "requirement_completion": 1.0,
                 "outcome_as_expected": None, "model_calls": 4, "seconds": 2, "asked": a, "expect_clarification": e}
                for a, e in ((True, True), (True, False), (False, False))]
        s = summarize(rows)[0]
        self.assertEqual((s["clarification_recall"], s["clarification_precision"]), ("1/1", "1/2"))


if __name__ == "__main__":
    unittest.main()
