import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.kernel.llm import HttpModel, ModelError

TOKEN = "t" * 20


class Fake:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def ask(self, system, user, schema):
        self.calls.append((system, user, schema))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return schema.model_validate(r)


DRAFT = {"desired_outcome": "comparison", "acceptance_criteria": ["5 tools"]}
ASK = {**DRAFT, "decision_critical_unknowns": ["What budget?"]}


class Flow(unittest.TestCase):
    def client(self, *replies):
        self.db = tempfile.mkdtemp() + "/t.db"
        app = create_app(Fake(*replies), self.db, TOKEN)
        return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})

    def test_clarify_then_confirm(self):
        c = self.client(ASK, DRAFT)
        t = c.post("/tasks", json={"text": "compare tools"}).json()
        self.assertEqual(t["state"], "CLARIFICATION_REQUIRED")
        url = f"/tasks/{t['task_id']}"
        early = c.post(url + "/confirm", json={"version": t["version"]})
        self.assertEqual(early.status_code, 409)
        t2 = c.post(url + "/answers", json={"text": "$10 per user"}).json()
        self.assertEqual(c.post(url + "/confirm", json={"version": t["version"]}).status_code, 409)
        done = c.post(url + "/confirm", json={"version": t2["version"]}).json()
        self.assertEqual(done["state"], "INTENT_CONFIRMED")
        self.assertEqual(done["original_request"], "compare tools")
        self.assertEqual(c.post(url + "/answers", json={"text": "more"}).status_code, 409)

    def test_intake_asks_at_most_one_critical_question_and_prefers_inference(self):
        model = Fake({**DRAFT, "decision_critical_unknowns": [
            "What is the budget?", "What tone do you prefer?", "How long should it be?"
        ]})
        from probatum.kernel.store import Store
        from probatum.intent.intake import Intake, SYSTEM
        store = Store(tempfile.mkdtemp() + "/one-question.db")
        intake = Intake(store, model)
        task_id = intake.receive("Compare three project tools for a small team.")
        task = intake.draft(task_id)
        self.assertEqual(task["contract"]["decision_critical_unknowns"], ["What is the budget?"])
        self.assertIn("REMOVE", SYSTEM)
        self.assertIn("reasonable, conventional, low-risk details", SYSTEM)
        self.assertIn("at most ONE", SYSTEM)

    def test_answered_question_is_in_history_and_rephrased_repeat_is_suppressed(self):
        model = Fake(
            {**DRAFT, "decision_critical_unknowns": ["What is your project budget?"]},
            {**DRAFT, "decision_critical_unknowns": ["What budget should I use?"]},
        )
        from probatum.kernel.store import Store
        from probatum.intent.intake import Intake
        store = Store(tempfile.mkdtemp() + "/repeat-question.db")
        intake = Intake(store, model)
        task_id = intake.receive("Compare three project tools.")
        first = intake.draft(task_id)
        second = intake.draft(task_id, "$10 per user per month")
        self.assertEqual(first["contract"]["decision_critical_unknowns"], ["What is your project budget?"])
        self.assertEqual(second["contract"]["decision_critical_unknowns"], [])
        self.assertIn("Previously asked: What is your project budget?", model.calls[1][1])
        self.assertIn("User answered: $10 per user per month", model.calls[1][1])

    def test_model_outage_loses_nothing(self):
        c = self.client(ModelError("HTTP 429"), DRAFT)
        r = c.post("/tasks", json={"text": "compare tools"})
        self.assertEqual(r.status_code, 503)
        url = f"/tasks/{r.json()['task_id']}"
        self.assertEqual(c.get(url).json()["state"], "GATEWAY_RECORDED")
        self.assertEqual(c.post(url + "/retry").json()["state"], "INTENT_DRAFTED")

    def test_guards(self):
        c = self.client(DRAFT)
        self.assertEqual(c.get("/tasks/x", headers={"Authorization": "Bearer no"}).status_code, 401)
        self.assertEqual(c.get("/tasks/x").status_code, 404)
        self.assertEqual(c.post("/tasks", json={"text": "  "}).status_code, 422)
        c.post("/tasks", json={"text": "hi"})
        with self.assertRaises(sqlite3.IntegrityError):
            sqlite3.connect(self.db).execute("UPDATE tasks SET original='x'")

    def test_bad_model_reply_is_rejected(self):
        m = HttpModel("http://x", "k", "m")
        m._post = lambda body: "not json"
        from probatum.intent.intake import Draft
        with self.assertRaises(ModelError):
            m.ask("s", "u", Draft)


if __name__ == "__main__":
    unittest.main()
