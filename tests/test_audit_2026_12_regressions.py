"""Regression tests for audit findings."""
import asyncio
import io
import json
import os
import re
import tempfile
import unittest
import uuid
import zipfile
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from pydantic import BaseModel
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from probatum.api import create_app
from probatum.context.ingestion import ingest_document
from probatum.kernel.budget import BudgetedModel, model_usage_context
from probatum.kernel.llm import HttpModel, ModelError
from probatum.tools.search import Hit
from probatum.kernel.provider_health import ProviderHealthRegistry
from probatum.kernel.store import StorageLimitExceeded, Store
from probatum.kernel.task_budget import TaskBudgetExceeded, task_budget_context
from tests.fakes import Producer
from tests.test_run import Base
from tests.test_v016_task_families import IndependentReviewer, _api_task

PG_DSN = os.environ.get("PROBATUM_TEST_POSTGRES_DSN", "")


def object_storage():
    """PostgreSQL mode requires object storage; configure it for one test."""
    folder = tempfile.mkdtemp()
    return mock.patch.dict(os.environ, {
        "PROBATUM_OBJECT_STORE": "local", "PROBATUM_OBJECT_STORE_PATH": folder, "PROBATUM_OBJECT_ROOT": folder,
        "PROBATUM_OBJECT_STORE_ROOT": folder, "PROBATUM_OBJECT_SIGNING_SECRET": "y" * 40})


class Intake:
    def ask(self, system, user, schema):
        return schema.model_validate({"desired_outcome": "compare", "acceptance_criteria": ["costs"]})


def user(app, email):
    client = TestClient(app, raise_server_exceptions=False)
    body = client.post("/auth/register", json={"email": email, "password": "p" * 14}).json()
    client.headers["Authorization"] = "Bearer " + body["access_token"]
    return client, body["user"]["id"]


def task(client):
    t = client.post("/tasks", json={"text": "compare tools"}).json()
    client.post(f"/tasks/{t['task_id']}/confirm", json={"version": t["version"]})
    return t["task_id"]


class SharedHistory(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        self.db_path = str(Path(tempfile.mkdtemp()) / "t.db")
        self.app = create_app(Intake(), self.db_path, "")
        self.a, self.a_id = user(self.app, "a@example.com")
        self.b, _ = user(self.app, "b@example.com")
        self.source_task = task(self.a)
        self.a.post(f"/tasks/{self.source_task}/context/files",
                    json={"filename": "s.md", "text": "Zebra margin is 42 percent"})
        self.a.post(f"/tenants/tenant:{self.a_id}/members", json={"email": "b@example.com", "role": "VIEWER"})
        self.a.post(f"/tasks/{self.source_task}/sharing", json={"visibility": "TENANT_SHARED"})

    def test_viewer_cannot_copy_shared_task_sources(self):
        self.assertEqual(self.b.get(f"/tasks/{self.source_task}").status_code, 200)
        response = self.b.post(f"/tasks/{task(self.b)}/context/retrieve", json={
            "query": "Zebra margin", "task_refs": [self.source_task], "include_task_sources": False})
        self.assertEqual(response.status_code, 403, response.text)

    def test_revocation_reaches_copies_in_other_accounts(self):
        # A copy made before the fix: plant it directly, as the old retrieval did.
        store = Store(self.db_path)
        origin = store.sources(self.source_task, with_text=True)[0]
        other = task(self.b)
        store.add_source(other, "task_history_snapshot", origin["ref"], origin["sha256"], origin["text"],
                         "UNTRUSTED", "OK", [],
                         metadata={"source_provenance": {"source_task_id": self.source_task,
                                                         "source_task_source_id": origin["source_id"]}})
        response = self.a.request("DELETE", f"/tasks/{self.source_task}/context/sources/{origin['source_id']}",
                                  json={"reason": "leak"})
        self.assertEqual(response.status_code, 200, response.text)
        copy = store.sources(other, with_text=True)[0]
        self.assertEqual((copy["extraction_status"], copy.get("text") or ""), ("REVOKED", ""))


class CheckBinding(Base):
    def test_checks_bind_to_delivered_round(self):
        folder = tempfile.mkdtemp()
        with mock.patch("tests.test_run.tempfile.mkdtemp", return_value=folder):
            self.start(Producer())
        done = self.run_it(demo_fault="unsupported_claim")
        artifacts = {a["node_id"]: a for a in done["artifacts"]}
        self.assertEqual(artifacts["assurance_record"]["content"]["round_used"], 2)
        by_hash = {a["sha256"]: n for n, a in artifacts.items()}
        record = artifacts["assurance_record"]["content"]
        store = Store(folder + "/t.db")
        bound = {c.check_id.split(":")[-1]: by_hash.get(c.subject_hash)
                 for c in store.check_results(done["task_id"])}
        self.assertEqual(record["round_used"], 2)
        for gate, node in {"claim_support": "support_2", "review": "review_2",
                           "citations": "check_2", "alignment": "alignment_2"}.items():
            self.assertEqual(bound[gate], node, gate)


class FamilyRetry(unittest.TestCase):
    def test_rate_limit_pauses_instead_of_finalising(self):
        class Flaky(IndependentReviewer):
            calls = 0

            def ask(self, *args):
                Flaky.calls += 1
                if Flaky.calls == 1:
                    raise ModelError("HTTP 429", retryable=True, status_code=429)
                return super().ask(*args)

        client, done = _api_task(Path(tempfile.mkdtemp()), "Rewrite this document in a simpler style", "n.md",
                                 "Amina Bello may deliver 12 reports by 30 June 2027 [1].", evaluator=Flaky())
        self.assertEqual(done["state"], "ASSURING")  # resumable, not finalised
        again = client.post(f"/tasks/{done['task_id']}/run", json={})
        self.assertEqual(again.status_code, 202, again.text)
        self.assertEqual(client.get(f"/tasks/{done['task_id']}").json()["state"], "FINALIZED")


class PlatformAdmin(unittest.TestCase):
    ROUTES = ("/internal/ops", "/internal/alerts", "/internal/metrics")

    def test_only_listed_users_reach_internal_routes(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        db = str(Path(tempfile.mkdtemp()) / "t.db")
        with mock.patch.dict(os.environ, {"PROBATUM_ADMIN_USER_IDS": ""}):
            app = create_app(Intake(), db, "")
        operator, operator_id = user(app, "op@example.com")
        for route in self.ROUTES:
            self.assertEqual(operator.get(route).status_code, 403, route)
        with mock.patch.dict(os.environ, {"PROBATUM_ADMIN_USER_IDS": f" {operator_id} "}):
            app = create_app(Intake(), db, "")
        other, _ = user(app, "other@example.com")
        for route in self.ROUTES:
            self.assertEqual(TestClient(app, headers=dict(operator.headers)).get(route).status_code, 200, route)
            self.assertEqual(other.get(route).status_code, 403, route)


class IntakeMetering(unittest.TestCase):
    def test_intake_respects_model_call_quota(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        calls = []

        class Counting(Intake):
            def ask(self, *args):
                calls.append(1)
                return super().ask(*args)

        app = create_app(Counting(), str(Path(tempfile.mkdtemp()) / "t.db"), "")
        client, _ = user(app, "q@example.com")
        self.assertEqual(client.put("/usage/limits", json={"resource": "model_calls", "limit": 1}).status_code, 200)
        self.assertEqual(client.post("/tasks", json={"text": "one"}).status_code, 200)
        self.assertEqual(client.post("/tasks", json={"text": "two"}).status_code, 429)
        self.assertEqual(len(calls), 1)


MARKER = "OSPREY"


def make_private_task(client):
    t = client.post("/tasks", json={"text": f"compare tools for {MARKER}"}).json()
    url = f"/tasks/{t['task_id']}"
    client.post(url + "/confirm", json={"version": t["version"]})
    client.post(url + "/context/files", json={"filename": f"{MARKER}.txt", "text": f"Tool A costs $8. {MARKER}."})
    client.post(url + "/context/finalize")
    client.post(url + "/run")
    return t["task_id"]


def delete_account(client, email):
    return client.request("DELETE", "/account/data", json={
        "email": email, "current_password": "p" * 14, "confirm": True, "confirmation": "DELETE"})


def leftovers(store):
    found = []
    with closing(store._connect()) as db:
        for table, columns in Store.ERASABLE_LEDGERS.items():
            for column in columns:
                rows = db.execute(f"SELECT {column} FROM {table}").fetchall()
                if any(MARKER in str(row[0]) for row in rows):
                    found.append(f"{table}.{column}")
    return found


class Erasure(unittest.TestCase):
    def check(self, database):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(Producer(), database, "")
        email = f"{uuid.uuid4().hex}@example.com"
        client, _ = user(app, email)
        task_id = make_private_task(client)
        store = Store(database)
        self.assertTrue(leftovers(store))
        response = delete_account(client, email)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(leftovers(store), [])
        chain = store.verify_event_chain(task_id)
        self.assertEqual(chain["status"], "PASS", chain)
        self.assertGreater(chain["events_erased"], 0)
        for table in ("events", "audit_events", "artifacts"):  # guards are back
            with self.assertRaises(Exception), closing(store._connect()) as db, db:
                db.execute(f"UPDATE {table} SET task_id=task_id WHERE task_id=?", (task_id,))

    def test_account_deletion_erases_ledger_content(self):
        self.check(str(Path(tempfile.mkdtemp()) / "t.db"))

    @unittest.skipUnless(PG_DSN, "set PROBATUM_TEST_POSTGRES_DSN to an empty UTF-8 database")
    def test_erasure_on_postgres(self):
        with object_storage():
            self.check(PG_DSN)

    def test_backfill_erases_earlier_deletions(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        database = str(Path(tempfile.mkdtemp()) / "t.db")
        app = create_app(Producer(), database, "")
        client, _ = user(app, "old@example.com")
        make_private_task(client)
        with mock.patch.object(Store, "_erase_task_content_db", return_value=0):  # the old behaviour
            delete_account(client, "old@example.com")
        store = Store(database)
        store.erase_orphaned_history()
        self.assertTrue(leftovers(store))  # dry run changes nothing
        self.assertGreater(store.erase_orphaned_history(apply=True)["rows_redacted"], 0)
        self.assertEqual(leftovers(store), [])


class QuotaWindow(unittest.TestCase):
    def test_changing_window_cannot_reset_platform_ceiling(self):
        with mock.patch.dict(os.environ, {"PROBATUM_MAX_USER_JOB_ENQUEUES": "3"}):
            store = Store(str(Path(tempfile.mkdtemp()) / "q.db"))

            def spend():
                store.consume_usage("tenant:u", "u", "job_enqueues", count=1)

            for _ in range(3):
                spend()
            for window in (1, 60, 3600, 86400):
                store.set_usage_limit("tenant:u", "u", "job_enqueues", 3, window)
                with self.assertRaises(StorageLimitExceeded):
                    spend()


class OfficeExtraction(unittest.TestCase):
    @staticmethod
    def workbook(rows, dimension=None):
        book = Workbook()
        for row in rows:
            book.active.append(row)
        source = io.BytesIO()
        book.save(source)
        if dimension is None:
            return source.getvalue()
        target = io.BytesIO()
        with zipfile.ZipFile(source) as before, zipfile.ZipFile(target, "w") as after:
            for name in before.namelist():
                data = before.read(name)
                if name.endswith("sheet1.xml"):
                    data = re.sub(rb'<dimension ref="[^"]*"\s*/>', dimension, data)
                after.writestr(name, data)
        return target.getvalue()

    def test_declared_sheet_size_is_not_trusted(self):
        for dimension in (b'<dimension ref="A1"/>', b""):
            result = ingest_document(self.workbook([["a", "b"], ["LASTROW", 1]], dimension), "a.xlsx")
            self.assertIn("LASTROW", result["blocks"][0]["text"])
            self.assertEqual(result["blocks"][0]["status"], "OK")

    def test_gaps_keep_real_row_numbers(self):
        book = Workbook()
        book.active["A1"], book.active["C5"] = "first", "fifth"
        source = io.BytesIO()
        book.save(source)
        block = ingest_document(source.getvalue(), "a.xlsx")["blocks"][0]
        self.assertEqual(block["metadata"]["range"], "A1:C5")

    def test_dropped_columns_and_rows_are_reported(self):
        wide = ingest_document(self.workbook([[f"c{i}" for i in range(501)]]), "a.xlsx")["blocks"]
        self.assertEqual({x["status"] for x in wide}, {"TRUNCATED"})
        with mock.patch("probatum.context.ingestion.MAX_TABLE_ROWS", 2):
            tall = ingest_document(self.workbook([["a"], ["b"], ["c"]]), "a.xlsx")["blocks"]
        self.assertEqual(tall[-1]["status"], "TRUNCATED")

    def test_grouped_powerpoint_text_is_extracted(self):
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        outer = slide.shapes.add_group_shape()
        inner = outer.shapes.add_group_shape()
        inner.shapes.add_textbox(0, 0, Inches(2), Inches(1)).text_frame.text = "GROUPED CLAUSE"
        source = io.BytesIO()
        deck.save(source)
        blocks = ingest_document(source.getvalue(), "a.pptx")["blocks"]
        self.assertIn("GROUPED CLAUSE", blocks[0]["text"])


class DataExport(unittest.TestCase):
    def check(self, database):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        with object_storage():
            app = create_app(Producer(), database, "")
            client, _ = user(app, f"{uuid.uuid4().hex}@example.com")
            task_id = make_private_task(client)
            made = client.post("/data/exports")
            self.assertEqual(made.status_code, 202, made.text)
            archive = zipfile.ZipFile(io.BytesIO(client.get(made.json()["download_path"]).content))
        exported = json.loads(archive.read("tasks.json"))[0]["task"]
        self.assertIsInstance(exported, dict)
        self.assertEqual(exported["task_id"], task_id)

    def test_tasks_are_exported_as_objects(self):
        self.check(str(Path(tempfile.mkdtemp()) / "t.db"))

    @unittest.skipUnless(PG_DSN, "set PROBATUM_TEST_POSTGRES_DSN to an empty UTF-8 database")
    def test_export_on_postgres(self):
        self.check(PG_DSN)


class LeakCleanup(SharedHistory):
    """Inherits the shared-task setup; only the cleanup tests are defined here."""
    test_viewer_cannot_copy_shared_task_sources = None
    test_revocation_reaches_copies_in_other_accounts = None

    def plant(self, store, client, origin_task, origin):
        target = task(client)
        store.add_source(target, "task_history_snapshot", origin["ref"], origin["sha256"], "Zebra margin",
                         "UNTRUSTED", "OK", [], metadata={"source_provenance": {
                             "source_task_id": origin_task, "source_task_source_id": origin["source_id"]}})
        return target, store.sources(target, with_text=True)[0]

    @staticmethod
    def text(store, task_id):
        return store.sources(task_id, with_text=True)[0].get("text") or ""

    def test_revoked_copies_and_their_descendants_are_erased(self):
        store = Store(self.db_path)
        origin = store.sources(self.source_task)[0]
        response = self.a.request("DELETE", f"/tasks/{self.source_task}/context/sources/{origin['source_id']}",
                                  json={"reason": "leak"})
        self.assertEqual(response.status_code, 200, response.text)
        child, child_source = self.plant(store, self.b, self.source_task, origin)  # as the old code left it
        grandchild, _ = self.plant(store, self.b, child, child_source)
        report = store.clean_leaked_copies()
        self.assertEqual({x["reason"] for x in report["found"]}, {"revoked"})
        self.assertEqual(len(report["found"]), 2)
        self.assertTrue(self.text(store, child))  # dry run changes nothing
        self.assertEqual(store.clean_leaked_copies(apply=True)["redacted"], 2)
        self.assertEqual((self.text(store, child), self.text(store, grandchild)), ("", ""))
        self.assertEqual(store.verify_event_chain(child)["status"], "PASS")

    def test_unrevoked_cross_account_copies_need_an_explicit_flag(self):
        store = Store(self.db_path)
        origin = store.sources(self.source_task)[0]
        theirs, _ = self.plant(store, self.b, self.source_task, origin)
        own, _ = self.plant(store, self.a, self.source_task, origin)
        report = store.clean_leaked_copies(apply=True)
        self.assertEqual((len(report["found"]), report["redacted"]), (1, 0))
        store.clean_leaked_copies(apply=True, include_cross_account=True)
        self.assertEqual(self.text(store, theirs), "")
        self.assertTrue(self.text(store, own))  # the owner's own reuse is untouched


class CancelledJob(unittest.TestCase):
    def test_task_can_run_after_its_queued_job_is_cancelled(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(Producer(), str(Path(tempfile.mkdtemp()) / "t.db"), "", inline_jobs=False)
        client, _ = user(app, "c@example.com")
        task_id = task(client)
        client.post(f"/tasks/{task_id}/context/files", json={"filename": "a.txt", "text": "Tool A costs $8."})
        client.post(f"/tasks/{task_id}/context/finalize")
        first = client.post(f"/tasks/{task_id}/run").json()
        client.post(f"/jobs/{first['job_id']}/cancel")
        second = client.post(f"/tasks/{task_id}/run").json()
        self.assertEqual(second["job_status"], "QUEUED", second)
        self.assertNotEqual(second["job_id"], first["job_id"])
        self.assertEqual(client.post(f"/tasks/{task_id}/run").json()["job_id"], second["job_id"])


class UploadDoesNotBlock(unittest.TestCase):
    def test_parsing_runs_outside_the_event_loop(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(Intake(), str(Path(tempfile.mkdtemp()) / "t.db"), "")
        client, _ = user(app, "u@example.com")
        task_id = task(client)
        seen = []

        def record_loop(*args, **kwargs):
            try:
                asyncio.get_running_loop()
                seen.append("on-loop")
            except RuntimeError:
                seen.append("worker-thread")
            return ingest_document(*args, **kwargs)

        with mock.patch("probatum.context.ingestion.ingest_document", record_loop), \
                mock.patch("probatum.context.manager.ingest_document", record_loop, create=True):
            for url in (f"/tasks/{task_id}/context/upload", "/projects/p1/sources/upload"):
                response = client.post(url, files={"upload": ("a.txt", b"hello", "text/plain")})
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(seen, ["worker-thread", "worker-thread"])


class Answer(BaseModel):
    text: str = "ok"


class SpentTokens(unittest.TestCase):
    class Provider:
        identity = "p/m"
        calls = 0
        last_usage = {"total_tokens": 90, "cost_microunits": 7}

        def ask(self, *args):
            self.calls += 1
            return Answer()

    def check(self, database):
        store = Store(database)
        provider = self.Provider()
        model = BudgetedModel(store, provider)
        who = uuid.uuid4().hex
        tenant = "tenant:" + who
        store.set_usage_limit(tenant, who, "model_tokens", 100, 86400)
        with model_usage_context("t", who, tenant):
            model.ask("s", "u", Answer)
            for _ in range(4):
                with self.assertRaises(StorageLimitExceeded):
                    model.ask("s", "u", Answer)
        self.assertEqual(provider.calls, 2)  # the crossing call, then nothing more
        totals = {row["resource"]: row for row in store.usage_snapshot(tenant, who)["counters"]}
        self.assertEqual(totals["model_tokens"]["count"], 180)
        self.assertEqual(totals["provider_cost"]["cost_units"], 14)
        self.assertEqual(totals["model_calls"]["count"], 2)  # refused calls are not charged

    def test_overrun_is_recorded_and_blocks_later_calls(self):
        self.check(str(Path(tempfile.mkdtemp()) / "t.db"))

    @unittest.skipUnless(PG_DSN, "set PROBATUM_TEST_POSTGRES_DSN to an empty UTF-8 database")
    def test_overrun_on_postgres(self):
        with object_storage():
            self.check(PG_DSN)

    def test_task_budget_overrun_is_recorded_and_blocks_later_calls(self):
        store = Store(str(Path(tempfile.mkdtemp()) / "t.db"))
        provider = self.Provider()
        with task_budget_context("t", {"model_tokens": 100}, store=store):
            model = BudgetedModel(store, provider)
            with model_usage_context("t", "o", "tenant:o"):
                model.ask("s", "u", Answer)
                for _ in range(3):
                    with self.assertRaises(TaskBudgetExceeded):
                        model.ask("s", "u", Answer)
            # The next prompt is estimated before provider IO and is blocked
            # because the first provider-reported response left insufficient room.
            self.assertEqual(provider.calls, 1)
            self.assertEqual(store.task_budget_usage("t", "model_tokens"), 90)


class MemoryStaysWithItsOwner(SharedHistory):
    """Member memory must not be saved into the task owner's task."""
    test_viewer_cannot_copy_shared_task_sources = None
    test_revocation_reaches_copies_in_other_accounts = None

    def setUp(self):
        super().setUp()
        self.a.post(f"/tenants/tenant:{self.a_id}/members", json={"email": "b@example.com", "role": "MEMBER"})
        self.memory = self.b.post("/memory", json={
            "label": "compare tools costs", "content": "BPRIVATE compare tools costs"}).json()
        self.store = Store(self.db_path)

    def held(self, task_id):
        return "BPRIVATE" in str(self.store.sources(task_id, with_text=True))

    def test_member_cannot_include_memory_but_can_still_finalise(self):
        url = f"/tasks/{self.source_task}/context/finalize"
        refused = self.b.post(url, json={"include_memory": True})
        self.assertEqual(refused.status_code, 403, refused.text)
        self.assertFalse(self.held(self.source_task))
        self.assertEqual(self.b.post(url, json={}).status_code, 200)

    def test_member_memory_cannot_travel_through_history(self):
        own = task(self.b)
        self.b.post(f"/tasks/{own}/context/files", json={"filename": "a.txt", "text": "Tool A costs $8."})
        self.assertEqual(self.b.post(f"/tasks/{own}/context/finalize", json={"include_memory": True}).status_code, 200)
        self.assertTrue(self.held(own))  # your own task may use your own memory
        response = self.b.post(f"/tasks/{self.source_task}/context/retrieve", json={
            "query": "BPRIVATE compare tools", "task_refs": [own], "include_task_sources": False})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(self.held(self.source_task))

    def test_cleanup_erases_member_memory_and_keeps_the_owners(self):
        mine = self.a.post("/memory", json={"label": "mine", "content": "OWNERNOTE"}).json()
        for memory, text in ((self.memory, "BPRIVATE"), (mine, "OWNERNOTE")):
            self.store.add_source(self.source_task, "memory", "memory:" + memory["id"], memory["content_sha256"],
                                  text, "user_memory", "OK", [],
                                  metadata={"memory_provenance": {"memory_id": memory["id"]}})
        report = self.store.clean_leaked_copies(apply=True)
        self.assertEqual(([x["reason"] for x in report["found"]], report["redacted"]), (["member_memory"], 1))
        self.assertFalse(self.held(self.source_task))
        self.assertIn("OWNERNOTE", str(self.store.sources(self.source_task, with_text=True)))


@unittest.skipUnless(PG_DSN, "set PROBATUM_TEST_POSTGRES_DSN to an empty UTF-8 database")
class Postgres(unittest.TestCase):
    def setUp(self):
        storage = object_storage()
        storage.start()
        self.addCleanup(storage.stop)

    def test_core_paths(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(Intake(), PG_DSN, "")
        email = f"{uuid.uuid4().hex}@example.com"
        client, _ = user(app, email)
        again = client.post("/auth/register", json={"email": email, "password": "p" * 14})
        self.assertEqual(again.status_code, 422, again.text)
        first, second = task(client), task(client)
        added = client.post(f"/tasks/{first}/context/files", json={"filename": "n.md", "text": "Tool A costs 8"})
        self.assertEqual(added.status_code, 200, added.text)
        listed = client.get("/tasks")
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = [t.get("task_id", t.get("id")) for t in listed.json()["items"]]
        self.assertEqual(ids[:2], [second, first])
        for route in ("/me", "/usage", "/tasks", f"/tasks/{first}", f"/tasks/{first}/events",
                      f"/tasks/{first}/reviews", "/reviews", "/memory", "/projects/p1/sources"):
            response = client.get(route)
            self.assertLess(response.status_code, 500, f"{route}: {response.text}")


if __name__ == "__main__":
    unittest.main()


class ProviderOutage(unittest.TestCase):
    def test_repeated_failures_give_a_plain_message_not_a_crash(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        model = HttpModel("http://127.0.0.1:9/v1", "k", "outage-model", sleep=lambda _: None)
        app = create_app(model, str(Path(tempfile.mkdtemp()) / "t.db"), "")
        client, _ = user(app, "o@example.com")
        with mock.patch("probatum.kernel.llm.provider_health", ProviderHealthRegistry()), \
                self.assertLogs("probatum.llm", "WARNING") as logs:
            # Five failed requests open the breaker (retries do not count); the sixth is refused.
            replies = [client.post("/tasks", json={"text": "compare"}) for _ in range(6)]
        self.assertEqual({r.status_code for r in replies}, {503})
        self.assertNotIn("circuit", replies[-1].text)
        self.assertNotIn("network error", replies[0].text)
        self.assertIn("paused after repeated failures", " ".join(logs.output))


class ReasoningWithoutSources(unittest.TestCase):
    class Model:
        def __init__(self, name):
            self.identity = name

        def ask(self, system, user_prompt, schema):
            name = schema.__name__
            if name == "Draft":
                return schema.model_validate({"desired_outcome": "a schedule", "acceptance_criteria": ["gives an order"]})
            if name == "ReasonedDraft":
                return schema.model_validate({"answer_markdown": "Do A, then B."})
            return schema.model_validate({"status": "PASS", "summary": "fits", "criteria": [
                {"criterion_id": c["id"], "verdict": "MET", "note": "ok"} for c in json.loads(user_prompt)["criteria"]]})

    def test_runs_only_by_choice_and_is_never_marked_verified(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(self.Model("m/a"), str(Path(tempfile.mkdtemp()) / "t.db"), "", evaluator=self.Model("m/b"))
        client, _ = user(app, "r@example.com")
        url = f"/tasks/{task(client)}"
        done = client.post(url + "/context/finalize", json={"without_sources": True})
        self.assertEqual(done.json()["state"], "CONTEXT_READY", done.text)
        self.assertEqual(client.post(url + "/run").status_code, 202)
        result = client.get(url).json()
        self.assertEqual((result["state"], result["outcome"]), ("FINALIZED", "COMPLETE_WITH_LIMITATIONS"),
                         [a["content"].get("status_reasons") for a in result["artifacts"] if a["node_id"] == "assurance_record"])
        record = next(a for a in result["artifacts"] if a["node_id"] == "assurance_record")["content"]
        self.assertEqual(record["deliverable"]["markdown"], "Do A, then B.")
        self.assertIn("No sources were used", " ".join(record["limitations"]))

    def test_without_the_choice_a_source_is_still_required(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        app = create_app(self.Model("m/a"), str(Path(tempfile.mkdtemp()) / "t.db"), "")
        client, _ = user(app, "s@example.com")
        task_id = task(client)
        response = client.post(f"/tasks/{task_id}/context/finalize", json={})
        self.assertNotEqual(response.json().get("state"), "CONTEXT_READY", response.text)


class ResearchAgent(unittest.TestCase):
    class Model:
        identity = "m/agent"

        def __init__(self):
            self.prompts = []

        def ask(self, system, user_prompt, schema):
            if schema.__name__ == "Draft":
                return schema.model_validate({"desired_outcome": "compare", "acceptance_criteria": ["costs"]})
            self.prompts.append(user_prompt)
            n = len(self.prompts)
            return schema.model_validate({"queries": [f"query {n}a", f"query {n}b", f"query {n}b"], "reason": "gaps"})

    def setUp(self):
        os.environ.setdefault("PROBATUM_AUTH_SECRET", "x" * 40)
        self.model, self.searched = self.Model(), []

        def search(query):
            self.searched.append(query)
            return [Hit(f"https://example.com/{len(self.searched)}", "T", f"Price {len(self.searched)} dollars", True)]

        app = create_app(self.model, str(Path(tempfile.mkdtemp()) / "t.db"), "", search)
        self.client, _ = user(app, "agent@example.com")
        self.url = f"/tasks/{task(self.client)}"

    def allow(self):
        self.client.post(self.url + "/tool-grants", json={
            "tool_id": "web_search", "scopes": ["web_search:read"], "confirm": True, "reason": "test"})

    def test_agent_needs_permission(self):
        self.assertEqual(self.client.post(self.url + "/context/research").status_code, 403)
        self.assertEqual(self.searched, [])

    def test_agent_searches_within_limits_and_never_sees_files(self):
        self.client.post(self.url + "/context/files", json={"filename": "s.txt", "text": "PRIVATE salary figure"})
        self.allow()
        with mock.patch.dict(os.environ, {"PROBATUM_AGENT_MAX_SEARCHES": "3", "PROBATUM_AGENT_MAX_ROUNDS": "4"}):
            response = self.client.post(self.url + "/context/research")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.searched, ["query 1a", "query 1b", "query 2a"])
        self.assertEqual(response.json()["trace"]["stopped_because"], "search_limit")
        self.assertNotIn("PRIVATE", " ".join(self.model.prompts))
        self.assertEqual(len(self.client.get(self.url).json()["research_trace"]["steps"]), 3)
        self.assertEqual(self.client.post(self.url + "/context/finalize").json()["state"], "CONTEXT_READY")
