from __future__ import annotations

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.kernel.store import Store
from probatum.tools.search import Hit
from probatum.workers.service import TaskWorker
from tests.fakes import Evaluator, Producer, TEXT

TOKEN = "provider-resume-test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def test_durable_task_resumes_retryable_node_without_repeating_succeeded_nodes(tmp_path):
    producer = Producer(fail_write_once=True)
    evaluator = Evaluator()
    db_path = str(tmp_path / "provider-resume.db")
    app = create_app(producer, db_path, TOKEN, lambda _query: [Hit("https://source.example", "Source", TEXT, True)],
                     evaluator, inline_jobs=False)
    client = TestClient(app, headers=HEADERS)

    created = client.post("/tasks", json={"text": "Compare two writing tools"})
    assert created.status_code == 200, created.text
    task_id = created.json()["task_id"]
    confirmed = client.post(f"/tasks/{task_id}/confirm", json={"version": created.json()["version"]})
    assert confirmed.status_code == 200, confirmed.text
    source = client.post(f"/tasks/{task_id}/context/files", json={"filename": "source.txt", "text": TEXT})
    assert source.status_code == 200, source.text
    finalized = client.post(f"/tasks/{task_id}/context/finalize")
    assert finalized.status_code == 200, finalized.text

    first_queue = client.post(f"/tasks/{task_id}/run", json={})
    assert first_queue.status_code == 202, first_queue.text
    store = Store(db_path)
    worker = TaskWorker(store, producer, evaluator)
    first_job = worker.run_once(first_queue.json()["job_id"], force_due=True)
    assert first_job["status"] == "PAUSED"

    paused = client.get(f"/tasks/{task_id}").json()
    assert paused["state"] == "PAUSED_RETRYABLE"
    assert any(node["status"] == "FAILED_RETRYABLE" for node in paused["plan"]["nodes"])
    succeeded_before_resume = {node["id"] for node in paused["plan"]["nodes"] if node["status"] == "SUCCEEDED"}
    assert succeeded_before_resume
    findings_calls_before_resume = producer.calls.count("Findings")
    assert findings_calls_before_resume == 1

    resume_queue = client.post(f"/tasks/{task_id}/run", json={})
    assert resume_queue.status_code == 202, resume_queue.text
    assert resume_queue.json()["job_id"] != first_queue.json()["job_id"]
    resumed_job = worker.run_once(resume_queue.json()["job_id"], force_due=True)
    assert resumed_job["status"] == "SUCCEEDED"

    completed = client.get(f"/tasks/{task_id}").json()
    assert completed["state"] == "FINALIZED"
    assert all(node["status"] == "SUCCEEDED" for node in completed["plan"]["nodes"])
    # Previously committed research nodes are reused from their artifact checkpoints.
    assert producer.calls.count("Findings") == findings_calls_before_resume
    client.close()
