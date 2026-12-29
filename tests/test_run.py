import tempfile
import unittest

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.orchestration.plan import build_plan, validate_plan
from probatum.tools.search import Hit
from tests.fakes import CLEAN, FAKE, GOOD, TEXT, Evaluator, Producer

TOKEN = "t" * 20


class Base(unittest.TestCase):
    def start(self, producer, evaluator=None):
        previous_client = getattr(self, "c", None)
        if previous_client is not None:
            previous_client.close()
        self.p, self.e = producer, evaluator or Evaluator()
        app = create_app(self.p, tempfile.mkdtemp() + "/t.db", TOKEN, lambda q: [Hit("https://a.example", "A", TEXT, True)], self.e)
        self.c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
        t = self.c.post("/tasks", json={"text": "compare tools"}).json()
        self.url = f"/tasks/{t['task_id']}"
        self.c.post(self.url + "/confirm", json={"version": t["version"]})
        self.c.post(self.url + "/context/files", json={"filename": "a.txt", "text": TEXT})
        self.c.post(self.url + "/context/finalize")

    def run_it(self, **opts):
        self.assertEqual(self.c.post(self.url + "/run", json=opts).status_code, 202)
        t = self.c.get(self.url).json()
        t["A"] = {a["node_id"]: a["content"] for a in t["artifacts"]}
        return t


class Runs(Base):
    def test_clean_run_is_verified(self):
        self.start(Producer(findings=[GOOD, FAKE]))
        t = self.run_it()
        self.assertEqual((t["state"], t["outcome"]), ("FINALIZED", "VERIFIED_COMPLETE"))
        self.assertEqual([f["id"] for f in t["A"]["quote_check"]["verified"]], ["F1"])
        self.assertEqual(t["A"]["quote_check"]["rejected"][0]["reason"], "quote not found in saved source")
        rec = t["A"]["assurance_record"]
        self.assertEqual(rec["evaluation"]["independence_level"], "SEPARATE_PROVIDER")
        self.assertEqual(rec["tools_and_actions"]["external_side_effects"], "none")
        self.assertEqual(t["spec"]["fidelity_diff"]["preserved"], ["compare tools"])

    def test_seeded_unsupported_claim_is_caught_and_repaired(self):
        self.start(Producer())
        t = self.run_it(demo_fault="unsupported_claim")
        rec = t["A"]["assurance_record"]
        self.assertEqual(t["outcome"], "VERIFIED_COMPLETE")
        self.assertEqual(rec["recovery"][0]["result"], "accepted")
        self.assertIn("claim_support", rec["recovery"][0]["fixed_gates"])
        self.assertNotIn("lifetime", rec["deliverable"]["markdown"])
        self.assertIn("lifetime", rec["first_draft_markdown"])
        self.assertEqual(rec["deviations"][0]["type"], "demo_fault_injected")
        # the faulty sentence had a valid citation: only the support check could catch it
        self.assertEqual(t["A"]["check"]["result"], "PASS")
        self.assertEqual(self.p.calls.count("Findings"), 1)  # repair did not redo research

    def test_failed_repair_stays_review_required(self):
        bad = CLEAN + "\n\nTool A has a free plan [F1]."
        self.start(Producer(report=bad, repair=bad), Evaluator(bad=("free plan",)))
        t = self.run_it()
        self.assertEqual(t["outcome"], "REVIEW_REQUIRED")
        self.assertTrue(any("claim_support" in r for r in t["A"]["assurance_record"]["status_reasons"]))

    def test_regression_keeps_earlier_report(self):
        self.start(Producer(report=CLEAN + "\n\nFree lifetime plan [F1].", repair=CLEAN + "\n\nInvented [F9]."))
        t = self.run_it()
        rec = t["A"]["assurance_record"]
        self.assertEqual(rec["round_used"], 1)
        self.assertIn("rejected: regression", rec["recovery"][0]["result"])
        self.assertEqual(t["outcome"], "REVIEW_REQUIRED")

    def test_same_model_reviewer_cannot_verify(self):
        self.start(Producer(), Evaluator(identity="producer.example/m"))
        t = self.run_it()
        self.assertEqual(t["outcome"], "COMPLETE_WITH_LIMITATIONS")
        self.assertEqual(t["A"]["assurance_record"]["evaluation"]["independence_level"], "SAME_MODEL")

    def test_unmet_criterion_is_partial(self):
        self.start(Producer(), Evaluator(criterion="NOT_MET"))
        self.assertEqual(self.run_it()["outcome"], "PARTIAL")

    def test_resume_after_writer_outage_does_not_redo_research(self):
        self.start(Producer(fail_write_once=True))
        t = self.run_it()
        self.assertEqual((t["state"], [(n["id"], n["status"]) for n in t["plan"]["nodes"]]),
                         ("PAUSED_RETRYABLE", [("requirements_map", "SUCCEEDED"), ("source_inventory", "SUCCEEDED"),
                                                ("research", "SUCCEEDED"), ("quote_check", "SUCCEEDED"),
                                                ("requirements_coverage_mapper", "SUCCEEDED"),
                                                ("outline_planner", "SUCCEEDED"), ("write", "FAILED_RETRYABLE"),
                                                ("check", "PENDING")]))
        self.assertEqual(self.run_it()["state"], "FINALIZED")
        self.assertEqual(self.p.calls.count("Findings"), 1)

    def test_resume_after_reviewer_outage_does_not_redo_support_check(self):
        self.start(Producer(), Evaluator(fail_once=True))
        t = self.run_it()
        self.assertEqual(t["state"], "ASSURING")
        self.assertIn("429", t["assurance_error"])
        t = self.run_it()
        self.assertEqual(t["state"], "FINALIZED")
        self.assertEqual(self.e.calls.count("Support"), 1)

    def test_nothing_verifiable_stops_the_task(self):
        self.start(Producer(findings=[FAKE]))
        t = self.run_it()
        self.assertEqual((t["state"], t["outcome"]), ("FINALIZED", "FAILED"))
        self.assertEqual(self.e.calls, [])

    def test_plan_validation_and_guards(self):
        p = build_plan()
        p["nodes"][0]["depends_on"] = ["check"]
        with self.assertRaises(ValueError):
            validate_plan(p)
        p = build_plan()
        p["nodes"][1]["capability_id"] = "shell"
        with self.assertRaises(ValueError):
            validate_plan(p)
        self.start(Producer())
        self.assertEqual(self.c.post(self.url + "/context/finalize").status_code, 409)
        self.run_it()
        self.assertEqual(self.c.post(self.url + "/run").status_code, 409)  # finished
        self.assertEqual(self.c.post(self.url + "/run", json={"demo_fault": "rm -rf"}).status_code, 422)


class Page(unittest.TestCase):
    def test_page_is_served_with_csp_and_no_inline_script(self):
        app = create_app(Producer(), tempfile.mkdtemp() + "/t.db", TOKEN)
        c = TestClient(app)
        r = c.get("/")
        self.assertIn("script-src 'self'", r.headers["content-security-policy"])
        self.assertNotIn("<script>", r.text)
        self.assertNotIn("innerHTML", c.get("/static/app.js").text)  # untrusted text only via textContent


if __name__ == "__main__":
    unittest.main()
