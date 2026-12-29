from __future__ import annotations

import hashlib
import json
import threading

import pytest

from probatum.assurance.controller import Assurance
from probatum.context.manager import Context
from probatum.context.source_index import SourceRetriever
from probatum.intent.intake import Intake
from probatum.kernel.store import Conflict, Store
from probatum.orchestration.orchestrator import Orchestrator
from probatum.reviews.service import ReviewManager
from probatum.api import create_app
from fastapi.testclient import TestClient
from tests.fakes import Evaluator, Producer, TEXT


def ready_task(store: Store, task_id: str, model: Producer, owner: str = "owner-a") -> str:
    intake = Intake(store, model)
    context = Context(store, None)
    task = intake.receive("Compare the project tools and explain cost and limitations.", owner)
    draft = intake.draft(task)
    intake.confirm(task, draft["version"])
    context.add_file(task, "notes.txt", TEXT)
    context.finalize(task)
    return task


def _ask_pause_once(store: Store, task_id: str, owner: str = "owner-a"):
    fired = False
    lock = threading.Lock()

    def pause():
        nonlocal fired
        with lock:
            if fired:
                return
            fired = True
        store.request_task_pause(task_id, owner,
            reason="Check the source inventory and verified findings before continuing.",
            title="Review execution checkpoint",
            instructions="Inspect completed steps and decide whether the remaining work should proceed.")
    return pause


def test_execution_intervention_pauses_at_committed_wave_and_resumes_same_plan(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "intervention-resume.db"))
    model = Producer()
    task_id = ready_task(store, "unused", model)
    orchestrator = Orchestrator(store, model)
    original = orchestrator._execute_capability
    pause = _ask_pause_once(store, task_id)

    def wrapped(rec, tid, node):
        result = original(rec, tid, node)
        if node["id"] == "requirements_map":
            pause()
        return result

    monkeypatch.setattr(orchestrator, "_execute_capability", wrapped)
    paused = orchestrator.run(task_id)
    assert paused["state"] == "WAITING_FOR_REVIEW"
    review_id = paused["execution_review_id"]
    review = store.review_request(review_id, "owner-a")
    assert review["review_type"] == "EXECUTION_INTERVENTION"
    assert review["status"] == "PENDING"
    assert review["snapshot"]["checkpoint"]["sha256"]
    assert review["snapshot"]["completed_nodes"]
    checkpoint_nodes = review["snapshot"]["checkpoint"]["nodes"]
    display_nodes = review["snapshot"]["checkpoint_display"]
    assert all(set(node) == {"id", "status", "attempts", "artifact_id"} for node in checkpoint_nodes)
    assert all("capability_id" in node and "label" in node for node in display_nodes)
    assert not any(n["status"] == "RUNNING" for n in paused["plan"]["nodes"])

    decided = ReviewManager(store, "owner-a").decide(review_id, review["version"], "APPROVE", "Proceed from this checkpoint.")
    assert decided["status"] == "APPROVED"
    resumed = orchestrator.run(task_id)
    assert resumed["state"] == "ASSEMBLED"
    assert resumed["plan"]["plan_id"] == review["plan_id"]
    final = Assurance(store, model, Evaluator()).run(task_id)
    assert final["state"] == "FINALIZED"


def test_execution_intervention_rejection_blocks_task(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "intervention-reject.db"))
    model = Producer()
    task_id = ready_task(store, "unused", model)
    orchestrator = Orchestrator(store, model)
    original = orchestrator._execute_capability
    pause = _ask_pause_once(store, task_id)

    def wrapped(rec, tid, node):
        result = original(rec, tid, node)
        if node["id"] == "requirements_map":
            pause()
        return result

    monkeypatch.setattr(orchestrator, "_execute_capability", wrapped)
    paused = orchestrator.run(task_id)
    review = store.review_request(paused["execution_review_id"], "owner-a")
    rejected = ReviewManager(store, "owner-a").decide(review["id"], review["version"], "REJECT", "Evidence is incomplete.")
    assert rejected["status"] == "REJECTED"
    assert store.get(task_id, "owner-a")["state"] == "FINALIZED"
    with pytest.raises(Exception):
        orchestrator.run(task_id)


def test_intervention_review_cannot_authorize_changed_checkpoint(tmp_path, monkeypatch):
    store = Store(str(tmp_path / "intervention-tamper.db"))
    model = Producer()
    task_id = ready_task(store, "unused", model)
    orchestrator = Orchestrator(store, model)
    original = orchestrator._execute_capability
    pause = _ask_pause_once(store, task_id)

    def wrapped(rec, tid, node):
        result = original(rec, tid, node)
        if node["id"] == "requirements_map":
            pause()
        return result

    monkeypatch.setattr(orchestrator, "_execute_capability", wrapped)
    paused = orchestrator.run(task_id)
    review = store.review_request(paused["execution_review_id"], "owner-a")
    rec = store.get(task_id, "owner-a")
    tampered = dict(rec["plan"])
    tampered["execution_wave_count"] += 1
    rec["plan"] = tampered
    store.save(task_id, rec["version"], rec["state"], {k: v for k, v in rec.items()
        if k not in {"task_id", "original_request", "state", "version", "owner_id"}}, "tamper simulation")
    with pytest.raises((ValueError, Conflict)):
        ReviewManager(store, "owner-a").decide(review["id"], review["version"], "APPROVE", "approve")
    assert store.review_request(review["id"], "owner-a")["status"] == "PENDING"


def test_execution_waves_are_saved_as_immutable_artifacts(tmp_path):
    store = Store(str(tmp_path / "wave-artifacts.db"))
    model = Producer()
    task_id = ready_task(store, "unused", model)
    record = Orchestrator(store, model).run(task_id)
    summaries = [a for a in store.artifacts(task_id, latest_only=False) if a["kind"] == "execution_wave"]
    assert summaries
    decoded = [json.loads(a["content"]) for a in summaries]
    assert all(x["wave_id"].startswith("wave_") for x in decoded)
    assert all(x["status"] in {"SUCCEEDED", "FAILED", "RETRY_PENDING", "INCOMPLETE"} for x in decoded)
    assert record["plan"]["execution_wave_count"] == len(decoded)
    assert record["plan"]["last_execution_wave"]["wave_id"] == decoded[-1]["wave_id"]


def test_historical_task_retrieval_requires_explicit_owned_task_refs(tmp_path):
    store = Store(str(tmp_path / "history-retrieval.db"))
    prior_id, current_id = "prior-task", "current-task"
    store.create(prior_id, "old research", "owner-a")
    store.create(current_id, "new task", "owner-a")
    old_text = "The approved project charter defines scope boundaries, deliverables, exclusions and acceptance criteria."
    store.add_source(prior_id, "file", "charter.md", hashlib.sha256(old_text.encode()).hexdigest(),
                     old_text, "user_provided", "OK", [])
    retriever = SourceRetriever(store, "owner-a")

    local_only = retriever.search(current_id, "project charter scope boundaries", include_task_sources=True)
    assert local_only["candidate_count"] == 0

    historical = retriever.search(current_id, "project charter scope boundaries", include_task_sources=False,
                                  task_refs=[prior_id])
    assert historical["items"]
    assert historical["items"][0]["source_scope"] == "TASK_HISTORY"
    assert historical["items"][0]["source_task_id"] == prior_id
    assert historical["selected_task_refs"] == [prior_id]


def test_historical_task_retrieval_enforces_owner_and_explicit_scope(tmp_path):
    store = Store(str(tmp_path / "history-owner.db"))
    store.create("prior-a", "owner A task", "owner-a")
    store.create("current-b", "owner B task", "owner-b")
    text = "Confidential architecture boundary and project acceptance criteria."
    store.add_source("prior-a", "file", "architecture.md", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    retriever = SourceRetriever(store, "owner-b")
    with pytest.raises(KeyError):
        retriever.search("current-b", "architecture boundary", include_task_sources=False, task_refs=["prior-a"])
    with pytest.raises(ValueError):
        retriever.search("current-b", "architecture boundary", include_task_sources=False, task_refs=["current-b", "current-b"])
    with pytest.raises(ValueError):
        retriever.search("current-b", "architecture boundary", include_task_sources=False,
                         task_refs=[f"task-{n}" for n in range(11)])


def test_imported_historical_source_becomes_immutable_provenance_snapshot(tmp_path):
    store = Store(str(tmp_path / "history-import.db"))
    model = Producer()
    source_task = ready_task(store, "unused-prior", model)
    # Context manager needs the destination task to be in CONTEXT_COLLECTING.
    intake = Intake(store, model)
    target = intake.receive("Use prior project context", "owner-a")
    draft = intake.draft(target)
    intake.confirm(target, draft["version"])
    context = Context(store, None)
    context._open(target)
    text = "Historic architecture decisions and acceptance criteria for the project."
    store.add_source(source_task, "file", "decisions.md", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    retrieved = SourceRetriever(store, "owner-a").search(target, "historic architecture decisions",
                    include_task_sources=False, task_refs=[source_task])
    result = context.import_retrieved(target, retrieved["items"], retrieved["query_sha256"])
    assert result["imported"]
    snapshot = next(s for s in store.sources(target, with_text=True) if s["kind"] == "task_history_snapshot")
    assert snapshot["text"] == text
    assert snapshot["metadata"]["source_provenance"]["source_task_id"] == source_task
    assert snapshot["metadata"]["source_provenance"]["authorization"] == "explicit_user_selected_task_ref"


def test_history_source_delete_does_not_change_target_snapshot(tmp_path):
    store = Store(str(tmp_path / "history-retention.db"))
    model = Producer()
    source_task = ready_task(store, "unused-prior", model)
    intake = Intake(store, model)
    target = intake.receive("Use prior project context", "owner-a")
    draft = intake.draft(target)
    intake.confirm(target, draft["version"])
    context = Context(store, None)
    context._open(target)
    text = "Historical architecture constraints and project boundaries."
    store.add_source(source_task, "file", "constraints.md", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    retrieved = SourceRetriever(store, "owner-a").search(target, "architecture constraints", include_task_sources=False,
                                                         task_refs=[source_task])
    context.import_retrieved(target, retrieved["items"], retrieved["query_sha256"])
    before = next(s for s in store.sources(target, with_text=True) if s["kind"] == "task_history_snapshot")
    import sqlite3
    with sqlite3.connect(store.path) as db:
        db.execute("DELETE FROM sources WHERE task_id=?", (source_task,))
    after = next(s for s in store.sources(target, with_text=True) if s["kind"] == "task_history_snapshot")
    assert after["text"] == before["text"] and after["sha256"] == before["sha256"]


def test_api_historical_retrieval_requires_explicit_owned_task_refs(tmp_path):
    token = "cross-task-api-token-000000"
    client = TestClient(create_app(model=Producer(), db=str(tmp_path / "history-api.db"),
                                   token=token, inline_jobs=False))
    client.headers["Authorization"] = f"Bearer {token}"

    prior = client.post("/tasks", json={"text": "Store prior project architecture decisions and constraints."})
    assert prior.status_code == 200
    prior_id = prior.json()["task_id"]
    prior_version = client.get(f"/tasks/{prior_id}").json()["version"]
    assert client.post(f"/tasks/{prior_id}/confirm", json={"version": prior_version}).status_code == 200
    prior_text = "The project architecture requires a single durable worker, idempotent retries, and explicit source provenance."
    assert client.post(f"/tasks/{prior_id}/context/files", json={"filename": "architecture.md", "text": prior_text}).status_code == 200

    target = client.post("/tasks", json={"text": "Use previously saved architecture constraints for this new task."})
    assert target.status_code == 200
    target_id = target.json()["task_id"]
    target_version = client.get(f"/tasks/{target_id}").json()["version"]
    assert client.post(f"/tasks/{target_id}/confirm", json={"version": target_version}).status_code == 200

    response = client.post(f"/tasks/{target_id}/context/retrieve", json={
        "query": "durable worker idempotent retries architecture constraints",
        "limit": 5, "include_task_sources": False, "task_refs": [prior_id],
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["selected_task_refs"] == [prior_id]
    assert payload["items"] and payload["items"][0]["source_scope"] == "TASK_HISTORY"
    assert any(item.get("added") for item in payload["import"]["imported"])
    saved = client.get(f"/tasks/{target_id}").json()["sources"]
    snapshot = next(x for x in saved if x["kind"] == "task_history_snapshot")
    assert snapshot["metadata"]["source_provenance"]["source_task_id"] == prior_id
