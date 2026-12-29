import json
import unittest

from probatum.skills import validate_manifest
from tests.fakes import Evaluator, Producer
from tests.test_run import Base


class Skills(Base):
    def done(self, evaluator=None):
        self.start(Producer(), evaluator)
        self.run_it()
        r = self.c.post(self.url + "/skill", json={"name": "Cost compare"})
        self.assertEqual(r.status_code, 200)
        return r.json()

    def checks(self, k):
        return {c["check_id"]: c["pass_state"] for c in k["validation"]["checks"]}

    def test_draft_needs_negative_example_tests_and_approval(self):
        k = self.done()
        self.assertEqual((k["status"], k["validation"]["result"]), ("DRAFT", "FAIL"))
        c = self.checks(k)
        self.assertEqual((c["negative_triggers"], c["tests_passed"], c["capabilities_registered"], c["graph_valid"]), ("FAIL", "UNKNOWN", "PASS", "PASS"))
        self.assertEqual(self.c.post(f"/skills/{k['id']}/approve").status_code, 409)
        self.assertEqual(self.c.post(f"/skills/{k['id']}/invoke", json={"text": "x"}).status_code, 409)
        self.c.post(f"/skills/{k['id']}/negatives", json={"text": "Write me a poem"})
        self.c.post(f"/skills/{k['id']}/tests")
        k = self.c.get(f"/skills/{k['id']}").json()
        self.assertEqual({r["case"]: r["passed"] for r in k["tests"]["results"]},
                         {"happy_path": True, "seeded_unsupported_claim": True, "no_usable_source": True, "missing_input": True})
        self.assertEqual((k["status"], k["validation"]["result"]), ("REVIEW_REQUIRED", "PASS"))
        k = self.c.post(f"/skills/{k['id']}/approve").json()
        self.assertEqual(k["status"], "APPROVED")
        t = self.c.post(f"/skills/{k['id']}/invoke", json={"text": "Compare tools for a bigger team"}).json()
        self.assertEqual(t["skill"]["id"], k["id"])
        self.assertEqual(t["state"], "INTENT_DRAFTED")
        self.assertEqual(self.c.get(f"/tasks/{t['task_id']}").json()["skill"]["version"], 1)

    def test_version_history_new_draft_and_deprecation(self):
        k = self.done()
        self.c.post(f"/skills/{k['id']}/negatives", json={"text": "not a cost comparison"})
        self.c.post(f"/skills/{k['id']}/tests")
        self.c.post(f"/skills/{k['id']}/approve")
        original = self.c.get(f"/skills/{k['id']}/versions").json()["items"]
        self.assertEqual([(v["version"], v["status"]) for v in original], [(1, "APPROVED")])
        self.c.post(f"/skills/{k['id']}/lifecycle/deprecate")
        self.assertEqual(self.c.get(f"/skills/{k['id']}").json()["status"], "DEPRECATED")
        draft = self.c.post(f"/skills/{k['id']}/versions").json()
        self.assertEqual((draft["version"], draft["status"]), (2, "DRAFT"))
        history = self.c.get(f"/skills/{k['id']}/versions").json()["items"]
        self.assertEqual([(v["version"], v["status"]) for v in history], [(2, "DRAFT"), (1, "APPROVED")])
        self.assertEqual(self.c.post(f"/skills/{k['id']}/invoke", json={"text": "new request"}).status_code, 409)

    def test_revocation_blocks_new_invocations_and_preserves_approved_snapshot(self):
        k = self.done()
        self.c.post(f"/skills/{k['id']}/negatives", json={"text": "not suitable"})
        self.c.post(f"/skills/{k['id']}/tests")
        self.c.post(f"/skills/{k['id']}/approve")
        self.assertEqual(self.c.post(f"/skills/{k['id']}/lifecycle/revoke").status_code, 200)
        self.assertEqual(self.c.get(f"/skills/{k['id']}").json()["status"], "REVOKED")
        self.assertEqual(self.c.post(f"/skills/{k['id']}/invoke", json={"text": "try"}).status_code, 409)
        versions = self.c.get(f"/skills/{k['id']}/versions").json()["items"]
        self.assertEqual((versions[0]["version"], versions[0]["status"]), (1, "APPROVED"))

    def test_failing_test_blocks_approval(self):
        k = self.done(Evaluator(bad=()))  # reviewer misses the seeded claim
        self.c.post(f"/skills/{k['id']}/negatives", json={"text": "poem"})
        self.c.post(f"/skills/{k['id']}/tests")
        k = self.c.get(f"/skills/{k['id']}").json()
        failed = [r["case"] for r in k["tests"]["results"] if not r["passed"]]
        self.assertEqual((k["status"], failed), ("DRAFT", ["seeded_unsupported_claim"]))
        self.assertEqual(self.c.post(f"/skills/{k['id']}/approve").status_code, 409)

    def test_cannot_save_unfinished_or_twice_and_manifest_checks_catch_tampering(self):
        self.start(Producer())
        self.assertEqual(self.c.post(self.url + "/skill").status_code, 409)  # nothing delivered yet
        self.run_it()
        self.c.post(self.url + "/skill")
        self.assertEqual(self.c.post(self.url + "/skill").status_code, 409)
        m = {"capability_refs": [["shell", "1"]], "tool_permissions": ["email:send"],
             "workflow_graph": {"nodes": [{"id": "a", "capability_id": "research_worker", "depends_on": ["a"]}]}, "test_suite": {"cases": []}}
        v = {c["check_id"]: c["pass_state"] for c in validate_manifest(m)["checks"]}
        self.assertEqual((v["fields_complete"], v["capabilities_registered"], v["graph_valid"], v["tool_scopes"], v["tests_defined"]),
                         ("FAIL",) * 5)

    def test_unavailable_source_failure_demo_through_the_api(self):
        self.start(Producer())
        t = self.run_it(demo_fault="source_unavailable")
        self.assertEqual(t["state"], "FINALIZED")  # only source dropped -> nothing to research -> honest stop
        self.assertEqual(t["outcome"], "FAILED")


if __name__ == "__main__":
    unittest.main()
