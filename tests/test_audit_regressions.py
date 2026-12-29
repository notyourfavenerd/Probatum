"""Regression tests: PDF source integrity, planner fallback, job retry, supervisor exit code."""
import hashlib
import io
import json
from subprocess import TimeoutExpired
import sys

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

from probatum import run_services
from probatum.api import create_app
from probatum.assurance.controller import Assurance
from probatum.auditors.execution import audit_execution
from probatum.context.manager import Context
from probatum.intent.intake import Intake
from probatum.kernel.store import Store
from probatum.orchestration import orchestrator as orchestrator_module
from probatum.orchestration.orchestrator import Orchestrator
from probatum.workers.service import TaskWorker
from tests.fakes import TEXT, Evaluator, Producer


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX signals")


def _pdf() -> bytes:
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer)
    page.drawString(50, 700, TEXT)
    page.showPage()
    page.save()
    return buffer.getvalue()


def _ready(tmp_path, model, add):
    store = Store(str(tmp_path / "t.db"))
    intake, context = Intake(store, model), Context(store, None)
    task_id = intake.receive("compare costs")
    draft = intake.draft(task_id)
    intake.confirm(task_id, draft["version"])
    add(context, task_id)
    context.finalize(task_id)
    return store, task_id


def _source_check(store, task_id):
    audit = audit_execution(store.get(task_id), store)
    return next(c["status"] for c in audit["checks"] if c["check_id"] == "source_snapshot_integrity")


def test_pdf_task_passes_execution_audit(tmp_path):
    model = Producer()
    store, task_id = _ready(tmp_path, model, lambda c, t: c.add_pdf(t, "a.pdf", _pdf()))
    Orchestrator(store, model).run(task_id)
    result = Assurance(store, model, Evaluator()).run(task_id)
    # v0.18 deliberately discloses that uploads were structurally inspected but
    # not independently antivirus-scanned when ClamAV is not configured.
    assert result["outcome"] == "COMPLETE_WITH_LIMITATIONS"
    limitations = result["assurance_record"]["limitations"]
    assert any("antivirus scanning was not configured" in item for item in limitations)


@pytest.mark.parametrize("column,value", [("text", "altered"), ("sha256", "0" * 64)])
def test_altered_pdf_source_still_fails_audit(tmp_path, column, value):
    store, task_id = _ready(tmp_path, Producer(), lambda c, t: c.add_pdf(t, "a.pdf", _pdf()))
    import sqlite3
    with sqlite3.connect(store.path) as db:
        db.execute(f"UPDATE sources SET {column}=?", (value,))
    assert _source_check(store, task_id) == "FAIL"


def test_replayed_pdf_page_without_metadata_passes_audit(tmp_path):
    """Workflow tests re-add saved PDF pages as plain text snapshots."""
    store, task_id = _ready(tmp_path, Producer(),
                            lambda c, t: c.add_snapshot(t, "pdf_page", "a.pdf#page=1", TEXT, "user_provided", "OK"))
    assert _source_check(store, task_id) == "PASS"


CORE = [("research", "research_worker", []), ("quote_check", "quote_validator", ["research"]),
        ("check", "citation_validator", ["write"])]


@pytest.mark.parametrize("extra", [
    [("requirements_coverage_mapper", "requirements_coverage_mapper", ["quote_check"]),
     ("write", "report_writer", ["quote_check", "requirements_coverage_mapper"])],
    [("source_inventory", "source_inventory", ["quote_check"]),
     ("write", "report_writer", ["quote_check", "source_inventory"])],
])
def test_invalid_planner_graph_falls_back(tmp_path, extra):
    class Planner(Producer):
        def ask(self, system, user, schema):
            if schema.__name__ == "Draft":  # wording that does not require an outline
                return schema.model_validate({"desired_outcome": "pick a tool", "acceptance_criteria": ["cost"]})
            if schema.__name__ == "PlanProposal":
                return schema.model_validate({"rationale": "r", "assurance_profile": "STRICT", "nodes": [
                    {"id": i, "capability_id": c, "depends_on": d} for i, c, d in CORE + extra]})
            return super().ask(system, user, schema)

    model = Planner()
    store, task_id = _ready(tmp_path, model, lambda c, t: c.add_file(t, "a.txt", TEXT))
    record = Orchestrator(store, model, planner_enabled=True).run(task_id)
    assert record["state"] == "ASSEMBLED"
    assert record["plan"]["planning_mode"] == "RULE_BASED_FALLBACK"
    assert record["plan"]["assurance_profile"] == "STANDARD"  # a rejected proposal changes nothing
    assert record["plan"]["planner"]["fallback_reason"]


def test_run_endpoint_keeps_accepting_retries(tmp_path, monkeypatch):
    token = "t" * 20
    path = str(tmp_path / "t.db")
    model = Producer()
    client = TestClient(create_app(model=model, db=path, token=token, inline_jobs=False))
    client.headers["Authorization"] = f"Bearer {token}"
    task_id = client.post("/tasks", json={"text": "compare costs"}).json()["task_id"]
    version = client.get(f"/tasks/{task_id}").json()["version"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": version})
    client.post(f"/tasks/{task_id}/context/files", json={"filename": "a.txt", "text": TEXT})
    client.post(f"/tasks/{task_id}/context/finalize", json={})
    worker = TaskWorker(Store(path), model, Evaluator(), planner_enabled=False)
    real = orchestrator_module.compile_spec

    def broken(_record):
        raise RuntimeError("boom")

    monkeypatch.setattr(orchestrator_module, "compile_spec", broken)
    seen = set()
    for _ in range(5):
        job = client.post(f"/tasks/{task_id}/run", json={}).json()
        assert job["job_status"] == "QUEUED" and job["job_id"] not in seen
        seen.add(job["job_id"])
        assert worker.run_once(job["job_id"])["status"] == "FAILED"
    monkeypatch.setattr(orchestrator_module, "compile_spec", real)
    job = client.post(f"/tasks/{task_id}/run", json={}).json()
    assert client.post(f"/tasks/{task_id}/run", json={}).json()["job_id"] == job["job_id"]  # double click
    assert worker.run_once(job["job_id"])["status"] == "SUCCEEDED"


class _FakeChild:
    def __init__(self, exit_code=None, wait_timeout=False):
        self.exit_code = exit_code
        self.terminated = False
        self.killed = False
        self.wait_timeout = wait_timeout
        self.waited = False

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.terminated = True
        if self.exit_code is None:
            self.exit_code = 0

    def wait(self, timeout=None):
        self.waited = True
        if self.wait_timeout:
            raise TimeoutExpired("fake-child", timeout)
        return self.exit_code

    def kill(self):
        self.killed = True
        self.exit_code = -9


def test_unexpected_child_exit_is_a_failure():
    # Signal, clean and nonzero exits are all unexpected if the supervisor did
    # not request them; each must stop the sibling and produce a failing code.
    for exit_code in (-9, 0, 3):
        api, worker = _FakeChild(), _FakeChild(exit_code=exit_code)
        assert run_services.supervise([api, worker], sleep_fn=lambda _: None) == 1
        assert api.terminated
        assert api.waited and worker.waited


def test_requested_stop_is_clean():
    api, worker = _FakeChild(), _FakeChild()
    ticks = iter((False, True))
    assert run_services.supervise(
        [api, worker], sleep_fn=lambda _: None, stop_requested=lambda: next(ticks, True)
    ) == 0
    assert api.terminated and worker.terminated
    assert api.waited and worker.waited


def test_unresponsive_child_is_killed_after_wait_timeout():
    child = _FakeChild(exit_code=0, wait_timeout=True)
    assert run_services.supervise([child], sleep_fn=lambda _: None) == 1
    assert child.killed


def test_launcher_starts_one_api_and_one_durable_worker(monkeypatch):
    commands = []
    children = [object(), object()]

    def fake_popen(command):
        commands.append(command)
        return children[len(commands) - 1]

    def fake_supervise(actual_children):
        assert actual_children == children
        return 0

    monkeypatch.setattr(run_services, "Popen", fake_popen)
    monkeypatch.setattr(run_services, "supervise", fake_supervise)
    monkeypatch.setenv("PORT", "8123")
    assert run_services.main() == 0
    assert len(commands) == 2
    assert "uvicorn" in commands[0]
    assert "8123" in commands[0]
    assert commands[1][-2:] == ["-m", "probatum.workers.run"]
