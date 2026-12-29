"""Regression: a worker that loses its job lease stops paying and writing."""
import sqlite3
import tempfile
from contextlib import closing

import pytest

from probatum.api import create_app
from probatum.kernel.store import Store
from probatum.workers.service import TaskWorker
from fastapi.testclient import TestClient
from tests.fakes import Evaluator, Producer
from tests.test_run import TEXT, TOKEN


class Recorder:
    def __init__(self, identity, real, log, on_call):
        self.identity, self.real, self.log, self.on_call = identity, real, log, on_call

    def ask(self, system, user, schema):
        self.log.append(schema.__name__)
        result = self.real.ask(system, user, schema)
        self.on_call(len(self.log))
        return result


def ready_task():
    db = tempfile.mkdtemp() + "/t.db"
    client = TestClient(create_app(Producer(), db, TOKEN), headers={"Authorization": f"Bearer {TOKEN}"})
    task = client.post("/tasks", json={"text": "compare tools"}).json()
    url = f"/tasks/{task['task_id']}"
    client.post(url + "/confirm", json={"version": task["version"]})
    client.post(url + "/context/files", json={"filename": "a.txt", "text": TEXT})
    client.post(url + "/context/finalize")
    return db, task["task_id"]


def run(steal_at):
    db, task_id = ready_task()
    store, log, seen = Store(db), [], {}
    job = store.enqueue_job(task_id, "k", payload={"kind": "TASK_RUN"})

    def steal(count):
        if count != steal_at:
            return
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE jobs SET worker_id='other', lease_token='other' WHERE id=?", (job["id"],))
        seen["artifacts"] = len(store.artifacts(task_id, latest_only=False))

    worker = TaskWorker(store, Recorder("p.example/m", Producer(), log, steal),
                        Recorder("e.example/m", Evaluator(), log, steal), worker_id="first")
    worker.run_once(job_id=job["id"], force_due=True)
    return db, store, task_id, job["id"], log, seen


TOTAL = None


def total_calls():
    global TOTAL
    if TOTAL is None:
        TOTAL = len(run(steal_at=0)[4])
    return TOTAL


@pytest.mark.parametrize("position", ["first", "middle", "last"])
def test_losing_the_lease_stops_the_run(position):
    steal_at = {"first": 1, "middle": total_calls() // 2, "last": total_calls()}[position]
    db, store, task_id, job_id, log, seen = run(steal_at)
    assert len(log) == steal_at, log
    assert len(store.artifacts(task_id, latest_only=False)) == seen["artifacts"]
    assert store.get(task_id)["state"] != "FINALIZED"
    assert store.job(job_id)["status"] == "RUNNING"  # left for the new owner

    # The next owner resumes from the saved state and finishes.
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("UPDATE jobs SET lease_until='2000-01-01T00:00:00+00:00' WHERE id=?", (job_id,))
    done = TaskWorker(store, Producer(), Evaluator(), worker_id="second").run_once(job_id=job_id, force_due=True)
    assert done["status"] == "SUCCEEDED", done
