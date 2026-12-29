"""Regression coverage for durable workers, PDF extraction and context ranking."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import sqlite3

import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

from probatum.api.app import create_app
from probatum.context.manager import Context
from probatum.context.retrieval import rank_sources
from probatum.context.sufficiency import ContextAssessment
from probatum.intent.intake import Intake
from probatum.kernel.store import Conflict, Store
from probatum.workers.service import TaskWorker
from tests.fakes import Evaluator, Producer, TEXT

TOKEN = "t" * 20
HEADERS = {"Authorization": "Bearer " + TOKEN}


def make_pdf(pages: list[str]) -> bytes:
    data = BytesIO()
    c = canvas.Canvas(data)
    for text in pages:
        if text:
            c.drawString(72, 720, text)
        c.showPage()
    c.save()
    return data.getvalue()


def ready(store: Store, model: Producer) -> str:
    intake, context = Intake(store, model), Context(store)
    task_id = intake.receive("compare tools")
    intake.confirm(task_id, intake.draft(task_id)["version"])
    context.add_file(task_id, "notes.txt", TEXT)
    context.finalize(task_id)
    return task_id


def test_job_claim_is_atomic_and_lease_token_fences_stale_worker(tmp_path):
    store = Store(str(tmp_path / "jobs.db"))
    store.create("task_a", "test", "owner_a")
    queued = store.enqueue_job("task_a", "idem-1", {"kind": "TASK_RUN"})
    first = store.claim_job("worker-a", lease_seconds=30)
    assert first and first["id"] == queued["id"]
    assert first["lease_token"] and first["lease_generation"] == 1
    assert store.claim_job("worker-b", lease_seconds=30) is None

    expired = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE jobs SET lease_until=? WHERE id=?", (expired, queued["id"]))
    second = store.claim_job("worker-b", lease_seconds=30)
    assert second and second["lease_generation"] == 2
    with pytest.raises(Conflict):
        store.finish_job(first["id"], "worker-a", first["lease_token"], "SUCCEEDED")
    done = store.finish_job(second["id"], "worker-b", second["lease_token"], "SUCCEEDED")
    assert done["status"] == "SUCCEEDED"


def test_durable_worker_executes_task_from_job_payload(tmp_path):
    store = Store(str(tmp_path / "worker.db"))
    model = Producer()
    task_id = ready(store, model)
    job = store.enqueue_job(task_id, "task-run-1", {"kind": "TASK_RUN"})
    worker = TaskWorker(store, model, Evaluator(), worker_id="worker-test")
    result = worker.run_once(job["id"])
    assert result["status"] == "SUCCEEDED"
    task = store.get(task_id)
    assert task["state"] == "FINALIZED"
    assert task["outcome"] in {"VERIFIED_COMPLETE", "COMPLETE_WITH_LIMITATIONS"}


def test_worker_reclaims_expired_job_and_resumes_from_task_checkpoint(tmp_path):
    class SimulatedProcessCrash(BaseException):
        pass

    class CrashOnce(Producer):
        crashed = False
        findings_attempts = 0

        def ask(self, system, user, schema):
            if schema.__name__ == "Findings":
                self.findings_attempts += 1
                if not self.crashed:
                    self.crashed = True
                    raise SimulatedProcessCrash()
            return super().ask(system, user, schema)

    store = Store(str(tmp_path / "restart.db"))
    model = CrashOnce()
    task_id = ready(store, model)
    job = store.enqueue_job(task_id, "task-run-restart", {"kind": "TASK_RUN"})
    first = TaskWorker(store, model, Evaluator(), worker_id="worker-before-crash", lease_seconds=30)
    with pytest.raises(SimulatedProcessCrash):
        first.run_once(job["id"])
    assert store.job(job["id"])["status"] == "RUNNING"

    expired = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE jobs SET lease_until=? WHERE id=?", (expired, job["id"]))
    restarted = TaskWorker(store, model, Evaluator(), worker_id="worker-after-restart", lease_seconds=30)
    result = restarted.run_once()
    assert result["status"] == "SUCCEEDED"
    assert store.get(task_id)["state"] == "FINALIZED"
    assert model.findings_attempts == 2


def test_pdf_upload_creates_page_level_provenance(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "api.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/tasks", json={"text": "compare the supplied documents"}).json()
    task_id = created["task_id"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]})
    pdf = make_pdf(["First page contains the project budget.", "Second page lists delivery milestones."])
    response = client.post(f"/tasks/{task_id}/context/pdf", files={"upload": ("brief.pdf", pdf, "application/pdf")})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total_pages"] == 2
    assert [p["page_number"] for p in data["pages"]] == [1, 2]
    task = client.get(f"/tasks/{task_id}").json()
    assert [s["ref"] for s in task["sources"]] == ["brief.pdf#page=1", "brief.pdf#page=2"]
    assert task["sources"][1]["metadata"]["pdf_sha256"] == data["pdf_sha256"]
    assert task["sources"][1]["metadata"]["page_number"] == 2


def test_scanned_pdf_page_is_explicitly_marked_ocr_required(tmp_path):
    app = create_app(model=Producer(), db=str(tmp_path / "api.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/tasks", json={"text": "summarize this scanned document"}).json()
    task_id = created["task_id"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]})
    response = client.post(f"/tasks/{task_id}/context/pdf",
                           files={"upload": ("scan.pdf", make_pdf([""]), "application/pdf")})
    assert response.status_code == 200
    assert response.json()["ocr_required_pages"] == [1]
    task = client.get(f"/tasks/{task_id}").json()
    assert task["sources"][0]["extraction_status"] == "OCR_REQUIRED"
    manifest = client.post(f"/tasks/{task_id}/context/finalize", json={}).json()["manifest"]
    assert any("OCR is required" in x for x in manifest["limitations"])
    assert manifest["sufficiency_disposition"] == "INSUFFICIENT"


def test_pdf_endpoint_rejects_invalid_signature_and_wrong_extension(tmp_path):
    app = create_app(model=Producer(), db=str(tmp_path / "api.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/tasks", json={"text": "review document"}).json()
    task_id = created["task_id"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]})
    wrong = client.post(f"/tasks/{task_id}/context/pdf", files={"upload": ("notes.txt", b"not pdf", "text/plain")})
    assert wrong.status_code == 422
    invalid = client.post(f"/tasks/{task_id}/context/pdf", files={"upload": ("notes.pdf", b"not pdf", "application/pdf")})
    assert invalid.status_code == 422


def test_context_ranker_orders_relevant_sources_and_exposes_reasons():
    sources = [
        {"source_id": 1, "ref": "budget.txt", "text": "The budget is 500 dollars and costs are fixed.",
         "trust_class": "user_provided", "extraction_status": "OK"},
        {"source_id": 2, "ref": "schedule.txt", "text": "The project schedule contains five milestones.",
         "trust_class": "user_provided", "extraction_status": "OK"},
    ]
    ranked = rank_sources("project budget costs", sources)
    assert ranked[0]["source_id"] == 1
    assert "budget" in ranked[0]["matched_terms"]
    assert ranked[0]["rank_method"] == "BM25_INSPIRED_LEXICAL"


def test_semantic_context_review_rejects_unknown_source_ids(tmp_path):
    class ContextModel:
        identity = "context.example/model"

        def ask(self, system, user, schema):
            assert schema is ContextAssessment
            return schema.model_validate({"assessments": [{"criterion_id": "c1", "status": "SUPPORTED_BY_CONTEXT",
                "source_ids": [1, 999], "rationale": "The source appears relevant."}], "overall_limitations": []})

    store = Store(str(tmp_path / "semantic.db"))
    model = Producer()
    intake = Intake(store, model)
    task_id = intake.receive("compare tools")
    draft = intake.draft(task_id)
    intake.confirm(task_id, draft["version"])
    context = Context(store, context_model=ContextModel())
    context.add_file(task_id, "notes.txt", TEXT)
    result = context.finalize(task_id)
    assessment = result["manifest"]["semantic_assessment"]
    assert assessment["status"] == "ASSESSED"
    assert assessment["assessments"][0]["status"] == "UNCERTAIN"
    assert assessment["assessments"][0]["source_ids"] == [1]
    assert "does not prove" in assessment["disclaimer"]


def test_legacy_database_migrates_to_durable_job_columns(tmp_path):
    path = tmp_path / "legacy-jobs.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, original TEXT NOT NULL, state TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL)")
        db.execute("CREATE TABLE sources(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, ref TEXT, sha256 TEXT, text TEXT, trust TEXT, status TEXT, flags TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(task_id, sha256))")
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, idempotency_key TEXT NOT NULL UNIQUE, worker_id TEXT, lease_until TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO tasks(id,original,state,version,data) VALUES('legacy-task','old request','GATEWAY_RECORDED',1,'{}')")
        db.execute("INSERT INTO jobs(id,task_id,status,attempts,idempotency_key,created_at,updated_at) VALUES('legacy-job','legacy-task','QUEUED',0,'legacy-idem','now','now')")
    store = Store(str(path))
    with sqlite3.connect(path) as db:
        jobs = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        sources = {row[1] for row in db.execute("PRAGMA table_info(sources)")}
        tasks = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
    assert {"payload_json", "lease_token", "lease_generation", "heartbeat_at", "run_after", "max_attempts"} <= jobs
    assert "metadata_json" in sources
    assert "owner_id" in tasks
    assert store.job("legacy-job")["payload"] == {}
    assert store.job("legacy-job")["max_attempts"] == 5


def test_api_durable_mode_enqueues_without_exposing_lease_secrets(tmp_path):
    db_path = str(tmp_path / "api-durable.db")
    model = Producer()
    app = create_app(model=model, evaluator=Evaluator(), db=db_path, token=TOKEN, inline_jobs=False)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/tasks", json={"text": "compare two project tools using the supplied evidence"}).json()
    task_id = created["task_id"]
    assert client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]}).status_code == 200
    assert client.post(f"/tasks/{task_id}/context/files", json={"filename": "notes.txt", "text": TEXT}).status_code == 200
    assert client.post(f"/tasks/{task_id}/context/finalize", json={}).status_code == 200

    queued = client.post(f"/tasks/{task_id}/run", json={})
    assert queued.status_code == 202
    job_id = queued.json()["job_id"]
    assert queued.json()["execution_mode"] == "durable_worker"
    health = client.get("/health").json()
    assert {"ok": True, "execution_mode": "durable_worker", "worker_required": True}.items() <= health.items()

    public_job = client.get(f"/jobs/{job_id}")
    assert public_job.status_code == 200
    assert public_job.json()["status"] == "QUEUED"
    assert "lease_token" not in public_job.json()
    assert "worker_id" not in public_job.json()

    worker = TaskWorker(Store(db_path), model, Evaluator(), worker_id="api-integration-worker")
    done = worker.run_once(job_id)
    assert done["status"] == "SUCCEEDED"
    assert client.get(f"/jobs/{job_id}").json()["status"] == "SUCCEEDED"
