"""Regression tests for the v0.8.0-alpha.1 audit findings."""
import json
import socket
import threading

import pytest
from fastapi.testclient import TestClient

from probatum.api.app import create_app
from probatum.assurance.controller import Assurance
from probatum.context.manager import Context
from probatum.intent.intake import Intake
from probatum.kernel.llm import HttpModel, ModelError
from probatum.kernel.store import Conflict, Store
from probatum.orchestration.orchestrator import Orchestrator
from probatum.skills import build_manifest, run_tests
from probatum.validators.citations import check_citations
from tests.fakes import TEXT, Evaluator, Producer

TOKEN = "t" * 20
H = {"Authorization": "Bearer " + TOKEN}


def ready(path, producer, text=TEXT):
    s = Store(str(path / "x.db"))
    intake, ctx = Intake(s, producer), Context(s)
    t = intake.receive("compare tools")
    intake.confirm(t, intake.draft(t)["version"])
    ctx.add_file(t, "a.txt", text)
    ctx.finalize(t)
    return s, t


def finished(path, producer, evaluator):
    s, t = ready(path, producer)
    Orchestrator(s, producer).run(t)
    Assurance(s, producer, evaluator).run(t)
    record = next(json.loads(a["content"]) for a in s.artifacts(t) if a["node_id"] == "assurance_record")
    return s, t, record


def client(path, producer=None, evaluator=None):
    return TestClient(create_app(model=producer or Producer(), evaluator=evaluator or Evaluator(),
                                 db=str(path / "api.db"), token=TOKEN))


def api_ready(c):
    d = c.post("/tasks", json={"text": "compare tools"}, headers=H).json()
    t = d["task_id"]
    c.post(f"/tasks/{t}/confirm", json={"version": d["version"]}, headers=H)
    c.post(f"/tasks/{t}/context/files", json={"filename": "a.txt", "text": TEXT}, headers=H)
    c.post(f"/tasks/{t}/context/finalize", json={}, headers=H)
    return t


def test_resume_after_crash_mid_node(tmp_path):
    class Crash(BaseException):
        pass

    class P(Producer):
        crashed = False

        def ask(self, system, user, schema):
            if schema.__name__ == "Findings" and not self.crashed:
                self.crashed = True
                raise Crash
            return super().ask(system, user, schema)

    p = P()
    s, t = ready(tmp_path, p)
    with pytest.raises(Crash):
        Orchestrator(s, p).run(t)
    assert Orchestrator(s, p).run(t)["state"] == "ASSEMBLED"


def test_resume_after_error_during_planning(tmp_path, monkeypatch):
    p = Producer()
    s, t = ready(tmp_path, p)
    o = Orchestrator(s, p)
    with monkeypatch.context() as m:
        m.setattr(o, "_plan_for_task", lambda rec: (_ for _ in ()).throw(ValueError("boom")))
        with pytest.raises(ValueError):
            o.run(t)
    assert o.run(t)["state"] == "ASSEMBLED"


def test_record_matches_gate_results(tmp_path):
    _, _, record = finished(tmp_path, Producer(), Evaluator())
    assert record["intent_alignment"]["status"] == record["gate_results"]["alignment"] == "PASS"
    assert record["execution_audit"]["status"] == "PASS"


@pytest.mark.parametrize("kind,ref", [("web", "https://example.com/pricing"), ("memory", "memory:mem_1@1")])
def test_workflow_tests_replay_non_file_sources(tmp_path, kind, ref):
    p, e = Producer(), Evaluator()
    s, t, record = finished(tmp_path, p, e)
    sources = s.sources(t, with_text=True)
    sources[0].update(kind=kind, ref=ref)
    m = build_manifest(s.get(t), record, sources, None, "u")
    assert all(x["passed"] for x in run_tests(m, p, e, sources)["results"])


def test_strict_workflow_uses_blind_evaluator(tmp_path):
    class Blind:
        identity = "blind.example/m"

        def ask(self, system, user, schema):
            return schema(status="PASS", findings=[])

    p, e = Producer(), Evaluator()
    s, t, record = finished(tmp_path, p, e)
    sources = s.sources(t, with_text=True)
    m = build_manifest(s.get(t), record, sources, None, "u")
    m["assurance_profile"] = "STRICT"
    assert all(x["passed"] for x in run_tests(m, p, e, sources, Blind())["results"])


def test_requirements_reach_prompts_and_select_strict(tmp_path):
    seen = {}

    class P(Producer):
        def ask(self, system, user, schema):
            if schema.__name__ == "Draft":
                return schema(desired_outcome="compare", acceptance_criteria=["costs"],
                              prohibited_actions=["NO-ACME"], must_preserve=["KEEP-EUR"])
            seen[schema.__name__] = system + "\n" + user  # workers get it in the system prefix
            return super().ask(system, user, schema)

    class E(Evaluator):
        def ask(self, system, user, schema):
            seen[schema.__name__] = system + "\n" + user  # workers get it in the system prefix
            return super().ask(system, user, schema)

    s, t, _ = finished(tmp_path, P(), E())
    for name in ("Findings", "Outline", "Report", "Review"):
        assert "NO-ACME" in seen[name] and "KEEP-EUR" in seen[name]
    assert s.get(t)["plan"]["assurance_profile"] == "STRICT"


def test_unapplied_answer_blocks_confirm(tmp_path):
    class P(Producer):
        down = False

        def ask(self, system, user, schema):
            if self.down:
                raise ModelError("HTTP 503")
            return super().ask(system, user, schema)

    p = P()
    s = Store(str(tmp_path / "x.db"))
    intake = Intake(s, p)
    t = intake.receive("compare tools")
    intake.draft(t)
    p.down = True
    with pytest.raises(ModelError):
        intake.draft(t, "Exclude Tool A")
    with pytest.raises(Conflict):
        intake.confirm(t, s.get(t)["version"])
    p.down = False
    intake.confirm(t, intake.draft(t)["version"])


def test_dropped_connection_is_retried():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    hits = []

    def serve():
        for _ in range(3):
            conn, _addr = server.accept()
            hits.append(1)
            conn.recv(65536)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    model = HttpModel(f"http://127.0.0.1:{server.getsockname()[1]}", "k", "m", sleep=lambda _: None)
    with pytest.raises(ModelError):
        model._post({})
    assert len(hits) == 3


def test_failed_job_can_be_retried(tmp_path, monkeypatch):
    c = client(tmp_path)
    t = api_ready(c)
    original = Store.save
    with monkeypatch.context() as m:
        def fail(self, *args):
            if args[2] == "COMPILED":
                raise OSError("database is locked")
            return original(self, *args)
        m.setattr(Store, "save", fail)
        c.post(f"/tasks/{t}/run", json={}, headers=H)
    c.post(f"/tasks/{t}/run", json={}, headers=H)
    assert c.get(f"/tasks/{t}", headers=H).json()["state"] == "FINALIZED"


def test_approved_workflow_retest_does_not_stick_active(tmp_path):
    c = client(tmp_path)
    t = api_ready(c)
    c.post(f"/tasks/{t}/run", json={}, headers=H)
    k = c.post(f"/tasks/{t}/skill", json={}, headers=H).json()["id"]
    c.post(f"/skills/{k}/negatives", json={"text": "write a poem"}, headers=H)
    c.post(f"/skills/{k}/tests", headers=H)
    assert c.post(f"/skills/{k}/approve", headers=H).status_code == 200
    assert c.post(f"/skills/{k}/tests", headers=H).status_code == 409
    assert c.get(f"/skills/{k}", headers=H).json()["active"] is False


def test_short_token_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "s" * 40)
    with pytest.raises(RuntimeError):
        create_app(model=Producer(), db=str(tmp_path / "x.db"), token="x")


def test_truncated_file_is_usable(tmp_path):
    s, t = ready(tmp_path, Producer(), TEXT + " x" * 100_001)
    assert s.get(t)["state"] == "CONTEXT_READY"


def test_memory_expiry_can_be_cleared_and_upload_is_capped(tmp_path):
    c = client(tmp_path)
    m = c.post("/memory", json={"label": "a", "content": "b", "expires_at": "2030-01-01T00:00:00Z"}, headers=H).json()
    assert c.patch(f"/memory/{m['id']}", json={"expires_at": None}, headers=H).json()["expires_at"] is None
    r = c.post("/tasks/none/context/files", json={"filename": "a.txt", "text": "a" * 2_000_001}, headers=H)
    assert r.status_code == 422


def test_blind_evaluator_sees_requirements(tmp_path):
    seen = {}

    class P(Producer):
        def ask(self, system, user, schema):
            if schema.__name__ == "Draft":
                return schema(desired_outcome="compare", acceptance_criteria=["costs"], prohibited_actions=["NO-ACME"])
            return super().ask(system, user, schema)

    class Blind:
        identity = "blind.example/m"

        def ask(self, system, user, schema):
            seen["user"] = user
            return schema(status="PASS", findings=[])

    p = P()
    s, t = ready(tmp_path, p)
    Orchestrator(s, p).run(t)
    Assurance(s, p, Evaluator(), Blind()).run(t)
    assert "NO-ACME" in seen["user"]


@pytest.mark.parametrize("md", ["## Tool A costs $3\nx [F1].", "a [F1].\n\n## Not covered\nTool B costs $3 per month.",
                                "a [F1].\n\n## Not covered\nUptime is 99.9%."])
def test_uncited_figure_in_exempt_text_fails(md):
    assert check_citations(md, {"F1"})["result"] == "FAIL"


def test_figure_from_the_request_may_be_repeated():
    md = "a [F1].\n\n## Not covered\nNo option under $10 was found."
    assert check_citations(md, {"F1"}, "keep it under $10")["result"] == "PASS"


def test_job_bookkeeping_error_does_not_stick_active(tmp_path, monkeypatch):
    c = client(tmp_path)
    t = api_ready(c)
    original = Store.update_job

    def fail(self, job_id, status, **kw):
        if status == "RUNNING":
            raise OSError("database is locked")
        return original(self, job_id, status, **kw)

    monkeypatch.setattr(Store, "update_job", fail)
    c.post(f"/tasks/{t}/run", json={}, headers=H)
    assert c.get(f"/tasks/{t}", headers=H).json()["active"] is False


def test_negative_added_as_tests_finish_is_kept(tmp_path, monkeypatch):
    c = client(tmp_path)
    t = api_ready(c)
    c.post(f"/tasks/{t}/run", json={}, headers=H)
    k = c.post(f"/tasks/{t}/skill", json={}, headers=H).json()["id"]
    original, threads = Store.save_skill, []

    def racing(self, skill_id, status, manifest):
        if status == "REVIEW_REQUIRED" and not threads:  # tests finished, result not yet saved
            th = threading.Thread(target=lambda: c.post(f"/skills/{k}/negatives", json={"text": "late"}, headers=H))
            threads.append(th)
            th.start()
            th.join(1)
        return original(self, skill_id, status, manifest)

    monkeypatch.setattr(Store, "save_skill", racing)
    c.post(f"/skills/{k}/tests", headers=H)
    threads[0].join()
    view = c.get(f"/skills/{k}", headers=H).json()
    assert view["trigger"]["negative_examples"] == ["late"] and view["tests"] and view["status"] == "REVIEW_REQUIRED"
