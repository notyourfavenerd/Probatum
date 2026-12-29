from __future__ import annotations

import re

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.kernel.store import Store
from probatum.workers.service import TaskWorker
from tests.fakes import Evaluator, Producer, TEXT

TOKEN = "v020-durable-test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def test_skill_tests_are_durable_jobs_in_production_mode(tmp_path):
    db_path = str(tmp_path / "durable-skill-test.db")
    app = create_app(Producer(), db_path, TOKEN, inline_jobs=False, evaluator=Evaluator())
    client = TestClient(app, headers=HEADERS)

    created = client.post("/tasks", json={"text": "Compare two writing tools"})
    assert created.status_code == 200, created.text
    task_id = created.json()["task_id"]
    confirmed = client.post(f"/tasks/{task_id}/confirm", json={"version": created.json()["version"]})
    assert confirmed.status_code == 200, confirmed.text
    added = client.post(f"/tasks/{task_id}/context/files", json={"filename": "source.txt", "text": TEXT})
    assert added.status_code == 200, added.text
    finalized = client.post(f"/tasks/{task_id}/context/finalize")
    assert finalized.status_code == 200, finalized.text

    queued_task = client.post(f"/tasks/{task_id}/run")
    assert queued_task.status_code == 202, queued_task.text
    task_job_id = queued_task.json()["job_id"]
    store = Store(db_path)
    worker = TaskWorker(store, Producer(), Evaluator())
    task_result = worker.run_once(task_job_id, force_due=True)
    assert task_result["status"] == "SUCCEEDED"
    assert client.get(f"/tasks/{task_id}").json()["state"] == "FINALIZED"

    created_skill = client.post(f"/tasks/{task_id}/skill", json={"name": "Durable test skill"})
    assert created_skill.status_code == 200, created_skill.text
    skill_id = created_skill.json()["id"]
    negative = client.post(f"/skills/{skill_id}/negatives", json={"text": "Write me a poem"})
    assert negative.status_code == 200, negative.text

    response = client.post(f"/skills/{skill_id}/tests")
    assert response.status_code == 202, response.text
    assert response.json()["execution_mode"] == "durable_worker"
    assert response.json()["job_status"] == "QUEUED"
    skill_job = store.job(response.json()["job_id"])
    assert skill_job["payload"]["kind"] == "SKILL_TEST"
    assert skill_job["payload"]["skill_id"] == skill_id
    assert client.get(f"/skills/{skill_id}").json()["status"] == "TESTING"

    # Recreate the API over the same database: the queued job and TESTING state
    # must remain visible, and a fresh worker must be able to claim it.
    restarted_app = create_app(Producer(), db_path, TOKEN, inline_jobs=False, evaluator=Evaluator())
    restarted_client = TestClient(restarted_app, headers=HEADERS)
    assert restarted_client.get(f"/jobs/{skill_job['id']}").json()["status"] == "QUEUED"
    worker_after_restart = TaskWorker(Store(db_path), Producer(), Evaluator())
    finished = worker_after_restart.run_once(skill_job["id"], force_due=True)
    assert finished["status"] == "SUCCEEDED"
    skill = restarted_client.get(f"/skills/{skill_id}").json()
    assert skill["status"] == "REVIEW_REQUIRED"
    assert all(item["passed"] for item in skill["tests"]["results"])
    assert restarted_client.get(f"/jobs/{skill_job['id']}").json()["status"] == "SUCCEEDED"
    restarted_client.close()


def test_api_has_no_fastapi_background_task_execution_paths():
    from pathlib import Path
    source = Path("probatum/api/app.py").read_text(encoding="utf-8")
    assert "BackgroundTasks" not in source
    assert ".add_task(" not in source
    # The only inline path is synchronous and explicitly for test/local development.
    assert "run_inline_job" in source
    assert "worker.run_once(job_id, force_due=True)" in source
