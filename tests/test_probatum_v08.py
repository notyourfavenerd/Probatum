"""Regression coverage for the Probatum v0.8 architecture increments."""
import json
import tempfile
import unittest

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.kernel.tasks import carry
from probatum.orchestration.plan import build_plan, validate_plan
from probatum.capabilities.base import TaskStoreView
from probatum.kernel.store import Store
from probatum.kernel.llm import ModelError
from probatum.agents.schemas import Report
from tests.fakes import Evaluator, Producer, TEXT
from tests.test_run import TOKEN


class AlwaysFailWriter(Producer):
    def ask(self, system, user, schema):
        if schema is Report:
            raise ModelError("provider unavailable")
        return super().ask(system, user, schema)


class ProbatumV08(unittest.TestCase):
    def app(self, producer=None, evaluator=None):
        app = create_app(producer or Producer(), tempfile.mkdtemp() + "/probatum.db", TOKEN,
                         lambda q: [], evaluator or Evaluator())
        return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})

    def create_ready_task(self, client, text="compare tools"):
        task = client.post("/tasks", json={"text": text}).json()
        url = f"/tasks/{task['task_id']}"
        confirmed = client.post(url + "/confirm", json={"version": task["version"]})
        self.assertEqual(confirmed.status_code, 200)
        client.post(url + "/context/files", json={"filename": "source.txt", "text": TEXT})
        finalized = client.post(url + "/context/finalize").json()
        self.assertEqual(finalized["state"], "CONTEXT_READY")
        return task["task_id"], url

    def test_account_authentication_and_tenant_isolation(self):
        c = self.app()
        a = c.post("/auth/register", json={"email": "UserA@example.com", "password": "a-very-long-password-123"})
        b = c.post("/auth/register", json={"email": "userb@example.com", "password": "another-long-password-456"})
        self.assertEqual(a.status_code, 200)
        self.assertEqual(b.status_code, 200)
        token_a, token_b = a.json()["access_token"], b.json()["access_token"]
        headers_a = {"Authorization": f"Bearer {token_a}"}
        headers_b = {"Authorization": f"Bearer {token_b}"}
        self.assertEqual(c.get("/me", headers=headers_a).json()["email"], "usera@example.com")
        self.assertEqual(c.get("/me", headers=headers_b).json()["email"], "userb@example.com")

        memory = c.post("/memory", headers=headers_a, json={"label": "Private preference", "content": "Use concise outputs for my tasks."})
        self.assertEqual(memory.status_code, 200)
        self.assertEqual(len(c.get("/memory", headers=headers_a).json()["items"]), 1)
        self.assertEqual(c.get("/memory", headers=headers_b).json()["items"], [])
        self.assertEqual(c.get(f"/memory/{memory.json()['id']}", headers=headers_b).status_code, 404)

        task = c.post("/tasks", headers=headers_a, json={"text": "A task belonging to user A"}).json()
        task_url = f"/tasks/{task['task_id']}"
        self.assertEqual(c.get(task_url, headers=headers_a).status_code, 200)
        self.assertEqual(c.get(task_url, headers=headers_b).status_code, 404)
        confirmed = c.post(task_url + "/confirm", headers=headers_a, json={"version": task["version"]})
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["contract"]["confirmed_by"], a.json()["user"]["id"])

        login = c.post("/auth/login", json={"email": "USERA@example.com", "password": "a-very-long-password-123"})
        self.assertEqual(login.status_code, 200)
        self.assertEqual(c.get("/me", headers={"Authorization": "Bearer " + login.json()["access_token"]}).status_code, 200)
        self.assertEqual(c.post("/auth/login", json={"email": "usera@example.com", "password": "wrong-password"}).status_code, 422)
        self.assertEqual(c.post("/auth/register", json={"email": "usera@example.com", "password": "a-very-long-password-123"}).status_code, 422)
        active_session = login.json()["access_token"]
        self.assertEqual(c.get("/me", headers={"Authorization": "Bearer " + active_session}).status_code, 200)
        self.assertEqual(c.post("/auth/logout", headers={"Authorization": "Bearer " + active_session}, json={}).status_code, 200)
        self.assertEqual(c.get("/me", headers={"Authorization": "Bearer " + active_session}).status_code, 401)

    def test_capabilities_get_task_scoped_read_only_store_access(self):
        store = Store(tempfile.mkdtemp() + "/scope.db")
        store.create("task-a", "A", owner_id="owner-a")
        store.create("task-b", "B", owner_id="owner-b")
        view = TaskStoreView(store, "task-a")
        self.assertEqual(view.sources("task-a"), [])
        self.assertEqual(view.artifacts("task-a"), [])
        with self.assertRaises(PermissionError):
            view.sources("task-b")
        self.assertFalse(hasattr(view, "save"))
        self.assertFalse(hasattr(view, "add_artifact"))

    def test_retry_exhaustion_moves_task_to_terminal_failure(self):
        c = self.app(AlwaysFailWriter())
        tid, url = self.create_ready_task(c)
        first = c.post(url + "/run", json={}).status_code
        self.assertEqual(first, 202)
        state = c.get(url).json()
        self.assertEqual(state["state"], "PAUSED_RETRYABLE")
        self.assertEqual(next(n for n in state["plan"]["nodes"] if n["id"] == "write")["status"], "FAILED_RETRYABLE")
        c.post(url + "/run", json={})
        c.post(url + "/run", json={})
        final = c.get(url).json()
        self.assertEqual(final["state"], "FINALIZED")
        self.assertEqual(final["outcome"], "FAILED")
        self.assertEqual(next(n for n in final["plan"]["nodes"] if n["id"] == "write")["status"], "FAILED_FINAL")
        self.assertTrue(any(a["node_id"] == "execution_failure" for a in final["artifacts"]))
        self.assertEqual(c.post(url + "/run", json={}).status_code, 409)

    def test_assurance_record_includes_alignment_execution_audit_and_event_trace(self):
        c = self.app()
        tid, url = self.create_ready_task(c)
        self.assertEqual(c.post(url + "/run", json={}).status_code, 202)
        task = c.get(url).json()
        record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
        gate_results = record["gate_results"]
        self.assertEqual(gate_results["alignment"], "PASS")
        self.assertEqual(gate_results["execution_audit"], "PASS")
        self.assertIn("alignment", {c["gate"] for c in record["checks_run"]})
        self.assertIn("execution_audit", {c["gate"] for c in record["checks_run"]})
        events = c.get(f"/tasks/{tid}/events").json()["items"]
        self.assertGreater(len(events), 5)
        self.assertEqual(events[0]["previous_hash"], "GENESIS")
        self.assertNotEqual(events[-1]["event_hash"], "")
        assurance = c.get(f"/tasks/{tid}/assurance").json()
        self.assertTrue(assurance["available"])

    def test_memory_is_explicit_user_controlled_scoped_and_opt_in_to_context(self):
        c = self.app()
        user_mem = c.post("/memory", json={"label": "Probatum preference", "content": "For Probatum work, prefer concise engineering plans and preserve source provenance.", "scope": "USER", "tags": ["probatum", "engineering"]})
        project_mem = c.post("/memory", json={"label": "Project only", "content": "For the Bluebird project, use the Bluebird data dictionary and the approved project glossary.", "scope": "PROJECT", "scope_ref": "project:bluebird", "tags": ["bluebird"]})
        self.assertEqual(user_mem.status_code, 200)
        self.assertEqual(project_mem.status_code, 200)
        user_memory_id, project_memory_id = user_mem.json()["id"], project_mem.json()["id"]
        self.assertEqual(len(c.get("/memory").json()["items"]), 2)
        self.assertEqual(c.post("/memory", json={"label": "secret", "content": "api_key=abc123"}).status_code, 422)
        self.assertEqual(c.post("/memory", json={"label": "unscoped project", "content": "Bluebird glossary", "scope": "PROJECT"}).status_code, 422)
        self.assertEqual(c.post("/memory", json={"label": "bad expiry", "content": "ordinary memory", "expires_at": "2030-01-01T00:00:00"}).status_code, 422)

        t1, u1 = self.create_ready_task(c, "Create concise engineering plans for Probatum work")
        kinds1 = {s["kind"] for s in c.get(u1).json()["sources"]}
        self.assertNotIn("memory", kinds1)

        task = c.post("/tasks", json={"text": "Create concise engineering plans for Probatum work"}).json()
        url = f"/tasks/{task['task_id']}"
        c.post(url + "/confirm", json={"version": task["version"]})
        c.post(url + "/context/files", json={"filename": "source.txt", "text": TEXT})
        finalized = c.post(url + "/context/finalize", json={"include_memory": True}).json()
        memory_refs = [s["ref"] for s in finalized["manifest"]["items"] if s["kind"] == "memory"]
        self.assertEqual(len(memory_refs), 1)
        self.assertIn(user_memory_id, memory_refs[0])
        self.assertNotIn(project_memory_id, memory_refs[0])

        task2 = c.post("/tasks", json={"text": "Bluebird project glossary and data dictionary"}).json()
        url2 = f"/tasks/{task2['task_id']}"
        c.post(url2 + "/confirm", json={"version": task2["version"]})
        c.post(url2 + "/context/files", json={"filename": "source.txt", "text": TEXT})
        finalized2 = c.post(url2 + "/context/finalize", json={"include_memory": True, "memory_scopes": ["USER", "PROJECT"],
            "memory_scope_refs": {"PROJECT": "project:bluebird"}}).json()
        memory_refs2 = [s["ref"] for s in finalized2["manifest"]["items"] if s["kind"] == "memory"]
        self.assertTrue(any(project_memory_id in ref for ref in memory_refs2))

        task3 = c.post("/tasks", json={"text": "Bluebird project glossary and data dictionary"}).json()
        url3 = f"/tasks/{task3['task_id']}"
        c.post(url3 + "/confirm", json={"version": task3["version"]})
        c.post(url3 + "/context/files", json={"filename": "source.txt", "text": TEXT})
        finalized3 = c.post(url3 + "/context/finalize", json={"include_memory": True, "memory_scopes": ["PROJECT"],
            "memory_scope_refs": {"PROJECT": "project:another"}}).json()
        refs3 = [s["ref"] for s in finalized3["manifest"]["items"] if s["kind"] == "memory"]
        self.assertEqual(refs3, [])
        self.assertEqual(c.delete(f"/memory/{user_memory_id}").status_code, 200)
        self.assertEqual(c.delete(f"/memory/{project_memory_id}").status_code, 200)
        self.assertEqual(c.get("/memory").json()["items"], [])

    def test_skill_manifest_does_not_embed_private_source_text_and_invocation_executes_its_graph(self):
        c = self.app()
        tid, url = self.create_ready_task(c)
        c.post(url + "/run", json={})
        saved = c.post(url + "/skill", json={"name": "Reusable comparison"}).json()
        skill_id = saved["id"]
        stored = c.get(f"/skills/{skill_id}").json()
        # Test fixtures are source IDs, not embedded user documents.
        raw = c.get(f"/skills/{skill_id}").json()
        self.assertNotIn("sources", json.dumps(raw).lower())
        self.assertTrue(raw["validation"]["result"] in {"FAIL", "INCOMPLETE"})
        c.post(f"/skills/{skill_id}/negatives", json={"text": "Write me a poem"})
        c.post(f"/skills/{skill_id}/tests")
        result = c.get(f"/skills/{skill_id}").json()
        self.assertTrue(all(x["passed"] for x in result["tests"]["results"]))
        c.post(f"/skills/{skill_id}/approve")
        invoked = c.post(f"/skills/{skill_id}/invoke", json={"text": "Compare tools for a larger team"}).json()
        inv_url = f"/tasks/{invoked['task_id']}"
        c.post(inv_url + "/confirm", json={"version": invoked["version"]})
        c.post(inv_url + "/context/files", json={"filename": "new-source.txt", "text": TEXT})
        self.assertEqual(c.post(inv_url + "/context/finalize").json()["state"], "CONTEXT_READY")
        c.post(inv_url + "/run", json={})
        final = c.get(inv_url).json()
        self.assertEqual(final["state"], "FINALIZED")
        self.assertEqual(final["plan"]["plan_kind"], "SKILL_EXECUTION")
        self.assertEqual([n["id"] for n in final["plan"]["nodes"]], stored["steps"])
        self.assertEqual(final["skill"]["version"], 1)

    def test_carry_preserves_new_domain_fields(self):
        payload = carry({"task_id": "t", "original_request": "x", "state": "RUNNING", "version": 3,
                         "contract": {}, "new_feature_field": {"keep": True}}, outcome="PARTIAL")
        self.assertEqual(payload["new_feature_field"], {"keep": True})
        self.assertNotIn("version", payload)

    def test_plan_validator_rejects_duplicate_edges_bad_versions_and_oversize(self):
        plan = build_plan()
        plan["nodes"][1]["depends_on"] = ["research", "research"]
        with self.assertRaises(ValueError):
            validate_plan(plan)
        plan = build_plan()
        plan["nodes"][0]["capability_version"] = "999"
        with self.assertRaises(ValueError):
            validate_plan(plan)
        plan = build_plan()
        plan["nodes"] = plan["nodes"] * 9
        with self.assertRaises(ValueError):
            validate_plan(plan)

    def test_tool_broker_requires_user_authorization_and_audits_outcomes(self):
        from probatum.tools.broker import ToolBroker, ToolPrincipal
        from probatum.tools.search import Hit
        store = Store(tempfile.mkdtemp() + "/broker.db")
        store.create("task-tool", "research request", owner_id="owner")
        broker = ToolBroker(store, lambda query: [Hit(url="https://example.test", title="Example", text="source", full=True)])
        task = store.get_task("task-tool")
        unauthenticated = ToolPrincipal(actor_id=task.owner_id, tenant_id=task.tenant_id)
        with self.assertRaises(PermissionError):
            broker.web_search("task-tool", "example", principal=unauthenticated)
        self.assertEqual([e["event_type"] for e in store.audit_events("task-tool")], ["TASK_CREATED", "TOOL_CALL_DENIED"])
        from tests.tool_helpers import grant_tool
        grant_tool(store, "task-tool", "web_search", ["web_search:read"], version="1.1")
        principal = ToolPrincipal(actor_id=task.owner_id, tenant_id=task.tenant_id,
            granted_scopes=frozenset({"web_search:read"}), task_permissions=frozenset({"web_search:read"}))
        results = broker.web_search("task-tool", "example", principal=principal)
        self.assertEqual(len(results), 1)
        events = store.audit_events("task-tool")
        self.assertEqual([e["event_type"] for e in events], ["TASK_CREATED", "TOOL_CALL_DENIED", "TOOL_GRANT_CREATED", "TOOL_CALL_STARTED", "TOOL_CALL_COMPLETED"])
        self.assertNotIn("example", json.dumps(events[3]["payload"]))
        self.assertEqual(events[3]["payload"]["cost_units"], 1)

    def test_legacy_database_migration_adds_account_and_memory_scope_columns(self):
        import sqlite3
        path = tempfile.mkdtemp() + "/legacy.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, original TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE TABLE memories(id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, scope TEXT NOT NULL, label TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL, status TEXT NOT NULL, source_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_verified_at TEXT, expires_at TEXT, version INTEGER NOT NULL DEFAULT 1)")
        Store(path)
        with sqlite3.connect(path) as db:
            task_columns = {r[1] for r in db.execute("PRAGMA table_info(tasks)")}
            memory_columns = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
        self.assertIn("owner_id", task_columns)
        self.assertIn("scope_ref", memory_columns)

    def test_tool_broker_records_failed_external_call_without_query_text(self):
        from probatum.tools.broker import ToolBroker, ToolPrincipal
        store = Store(tempfile.mkdtemp() + "/broker-failure.db")
        store.create("task-fail-tool", "research request", owner_id="owner")
        def fail(_query):
            raise RuntimeError("provider timeout")
        task = store.get_task("task-fail-tool")
        principal = ToolPrincipal(actor_id=task.owner_id, tenant_id=task.tenant_id,
            granted_scopes=frozenset({"web_search:read"}), task_permissions=frozenset({"web_search:read"}))
        from tests.tool_helpers import grant_tool
        grant_tool(store, "task-fail-tool", "web_search", ["web_search:read"], version="1.1")
        broker = ToolBroker(store, fail)
        with self.assertRaises(RuntimeError):
            broker.web_search("task-fail-tool", "private query string", principal=principal)
        events = store.audit_events("task-fail-tool")
        self.assertEqual([e["event_type"] for e in events], ["TASK_CREATED", "TOOL_GRANT_CREATED", "TOOL_CALL_STARTED", "TOOL_CALL_FAILED"])
        self.assertNotIn("private query string", json.dumps(events))

    def test_execution_auditor_checks_exact_artifact_lineage(self):
        from probatum.auditors.execution import audit_execution
        import hashlib
        class FakeStore:
            def artifacts(self, task_id, latest_only=False):
                return [{"artifact_id": 11, "node_id": "different-node", "kind": "report",
                         "sha256": hashlib.sha256(b"{}").hexdigest(), "content": "{}"}]
            def sources(self, task_id, with_text=True):
                return []
            def audit_events(self, task_id):
                return []
        plan = {"nodes": [{"id": "write", "capability_id": "report_writer", "capability_version": "1.0",
                           "depends_on": [], "required": True, "status": "SUCCEEDED", "attempts": 1,
                           "artifact_id": 11}]}
        result = audit_execution({"task_id": "t", "plan": plan}, FakeStore())
        check = next(c for c in result["checks"] if c["check_id"] == "artifact_integrity")
        self.assertEqual(check["status"], "FAIL")
        revocation_check = next(c for c in result["checks"] if c["check_id"] == "source_revocation_awareness")
        self.assertEqual(revocation_check["status"], "UNKNOWN")


    def test_adaptive_planner_adds_outline_only_for_complex_tasks(self):
        simple = build_plan({"brief": "Summarize these notes", "criteria": [{"id": "c1", "text": "Summarize"}]})
        self.assertNotIn("outline_planner", [n["id"] for n in simple["nodes"]])
        complex_plan = build_plan({"brief": "Prepare a detailed audit report", "criteria": [
            {"id": "c1", "text": "Coverage"}, {"id": "c2", "text": "Evidence"}, {"id": "c3", "text": "Risks"}]})
        ids = [n["id"] for n in complex_plan["nodes"]]
        self.assertIn("outline_planner", ids)
        writer = next(n for n in complex_plan["nodes"] if n["id"] == "write")
        self.assertIn("outline_planner", writer["depends_on"])
        self.assertEqual(complex_plan["planning_mode"], "RULE_BASED_ADAPTIVE")
        validate_plan(complex_plan)


if __name__ == "__main__":
    unittest.main()
