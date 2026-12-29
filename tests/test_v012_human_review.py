from __future__ import annotations

import json
import tempfile

import pytest
from fastapi.testclient import TestClient

from probatum.api.app import create_app
from probatum.kernel.store import Conflict, Store
from probatum.reviews.service import ReviewManager
from tests.fakes import Evaluator, Producer

TOKEN = "v012-human-review-token"
HEADERS = {"Authorization": "Bearer " + TOKEN}


class ApprovalProducer(Producer):
    def ask(self, system, user, schema):
        if schema.__name__ == "Draft":
            return schema.model_validate({
                "desired_outcome": "Compare supplied options with evidence",
                "acceptance_criteria": ["Compare costs", "Identify limitations"],
                "required_approvals": ["user approval of execution plan"],
            })
        return super().ask(system, user, schema)


def ready_api_task(client):
    draft = client.post("/tasks", json={"text": "Compare these two tools; ask before executing the plan."}).json()
    task_id = draft["task_id"]
    confirmed = client.post(f"/tasks/{task_id}/confirm", json={"version": draft["version"]})
    assert confirmed.status_code == 200
    added = client.post(f"/tasks/{task_id}/context/files", json={"filename": "notes.txt", "text": "Tool A costs $8 per user per month and supports Gantt charts."})
    assert added.status_code == 200
    finalized = client.post(f"/tasks/{task_id}/context/finalize", json={})
    assert finalized.status_code == 200
    return task_id


def test_review_snapshot_is_immutable_versioned_and_idempotent(tmp_path):
    store = Store(str(tmp_path / "reviews.db"))
    store.create("task-review", "review request", "owner-a")
    manager = ReviewManager(store, "owner-a")
    first = store.create_review_request("rev_one", "task-review", "owner-a", "DELIVERABLE_REVIEW",
        "Review output", "Check criteria", {"artifact_sha256": "abc"}, "same-key")
    retry = store.create_review_request("rev_two", "task-review", "owner-a", "DELIVERABLE_REVIEW",
        "Review output", "Check criteria", {"artifact_sha256": "abc"}, "same-key")
    assert first["id"] == retry["id"]
    assert first["snapshot_sha256"] == retry["snapshot_sha256"]
    with pytest.raises(Conflict):
        store.create_review_request("rev_three", "task-review", "owner-a", "DELIVERABLE_REVIEW",
            "Review output", "Check criteria", {"artifact_sha256": "changed"}, "same-key")
    decided = manager.decide(first["id"], 1, "APPROVE", "Looks good")
    assert decided["status"] == "APPROVED"
    assert decided["decision"] == "APPROVE"
    replay = manager.decide(first["id"], 1, "APPROVE", "Looks good")
    assert replay["id"] == decided["id"] and replay["version"] == decided["version"]
    with pytest.raises(Conflict):
        manager.decide(first["id"], 1, "REJECT", "Too late")


def test_review_request_is_owner_scoped(tmp_path):
    store = Store(str(tmp_path / "review-owner.db"))
    store.create("task-a", "A", "owner-a")
    store.create("task-b", "B", "owner-b")
    store.create_review_request("rev-a", "task-a", "owner-a", "DELIVERABLE_REVIEW",
        "Review", "Check", {"id": "a"}, "key-a")
    with pytest.raises(KeyError):
        store.review_request("rev-a", "owner-b")
    assert store.review_requests("owner-b") == []


def test_plan_approval_pauses_then_resumes_through_review_decision(tmp_path):
    app = create_app(model=ApprovalProducer(), evaluator=Evaluator(),
                     db=str(tmp_path / "approval-e2e.db"), token=TOKEN, inline_jobs=True)
    client = TestClient(app, headers=HEADERS)
    task_id = ready_api_task(client)
    run = client.post(f"/tasks/{task_id}/run", json={})
    assert run.status_code == 202
    task = client.get(f"/tasks/{task_id}").json()
    assert task["state"] == "WAITING_FOR_APPROVAL"
    pending = [r for r in task["reviews"] if r["review_type"] == "PLAN_APPROVAL"]
    assert len(pending) == 1 and pending[0]["status"] == "PENDING"
    review = pending[0]
    inbox = client.get("/reviews?status=PENDING")
    assert inbox.status_code == 200
    assert any(item["id"] == review["id"] for item in inbox.json()["items"])
    task_inbox = client.get(f"/tasks/{task_id}/reviews?status=PENDING")
    assert task_inbox.status_code == 200 and len(task_inbox.json()["items"]) == 1
    assert review["snapshot"]["plan"]["plan_id"] == task["plan"]["plan_id"]
    decision = client.post(f"/reviews/{review['id']}/decision", json={
        "expected_version": review["version"], "decision": "APPROVE", "comment": "Plan matches the confirmed request."})
    assert decision.status_code == 200, decision.text
    assert decision.json()["resume"]["job_status"] in {"QUEUED", "RUNNING", "PAUSED", "SUCCEEDED"}
    final = client.get(f"/tasks/{task_id}").json()
    assert final["state"] == "FINALIZED"
    assert final["outcome"] in {"VERIFIED_COMPLETE", "COMPLETE_WITH_LIMITATIONS", "PARTIAL", "REVIEW_REQUIRED"}
    assert next(r for r in final["reviews"] if r["id"] == review["id"])["status"] == "APPROVED"
    replay = client.post(f"/reviews/{review['id']}/decision", json={
        "expected_version": review["version"], "decision": "APPROVE", "comment": "Plan matches the confirmed request."})
    assert replay.status_code == 200, replay.text
    assert replay.json()["review"]["status"] == "APPROVED"
    assert replay.json()["resume"]["already_resumed"] is True


def test_store_rechecks_plan_snapshot_inside_decision_transaction(tmp_path):
    db_path = str(tmp_path / "plan-snapshot-race.db")
    app = create_app(model=ApprovalProducer(), evaluator=Evaluator(), db=db_path, token=TOKEN, inline_jobs=True)
    client = TestClient(app, headers=HEADERS)
    task_id = ready_api_task(client)
    client.post(f"/tasks/{task_id}/run", json={})
    task = client.get(f"/tasks/{task_id}").json()
    review = next(r for r in task["reviews"] if r["review_type"] == "PLAN_APPROVAL")
    changed_plan = dict(task["plan"])
    changed_plan["nodes"] = list(changed_plan.get("nodes", [])) + [{"id": "unreviewed", "capability_id": "not-authorized", "depends_on": []}]
    store = Store(db_path)
    record = store.get(task_id, "local-user")
    record["plan"] = changed_plan
    store.save(task_id, record["version"], record["state"], record, "tamper simulation for concurrency guard")
    with pytest.raises(Conflict):
        store.decide_review_request(review["id"], "local-user", review["version"], "APPROVE", "approve")
    assert store.review_request(review["id"], "local-user")["status"] == "PENDING"


def test_rejected_plan_approval_atomically_blocks_task(tmp_path):
    app = create_app(model=ApprovalProducer(), evaluator=Evaluator(),
                     db=str(tmp_path / "approval-reject.db"), token=TOKEN, inline_jobs=True)
    client = TestClient(app, headers=HEADERS)
    task_id = ready_api_task(client)
    client.post(f"/tasks/{task_id}/run", json={})
    task = client.get(f"/tasks/{task_id}").json()
    review = next(r for r in task["reviews"] if r["review_type"] == "PLAN_APPROVAL")
    decision = client.post(f"/reviews/{review['id']}/decision", json={
        "expected_version": review["version"], "decision": "REJECT", "comment": "The plan includes work I did not authorize."})
    assert decision.status_code == 200, decision.text
    blocked = client.get(f"/tasks/{task_id}").json()
    assert blocked["state"] == "FINALIZED"
    assert blocked["outcome"] == "BLOCKED"
    assert blocked["approval_rejection"]["review_id"] == review["id"]


def test_manual_deliverable_review_does_not_mutate_automated_outcome(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "deliverable-review.db"), token=TOKEN, inline_jobs=True)
    client = TestClient(app, headers=HEADERS)
    task_id = ready_api_task(client)
    client.post(f"/tasks/{task_id}/run", json={})
    task = client.get(f"/tasks/{task_id}").json()
    assert task["state"] == "FINALIZED"
    original_outcome = task["outcome"]
    response = client.post(f"/tasks/{task_id}/reviews", json={"title": "Human quality review", "instructions": "Check the final report against the confirmed criteria."})
    assert response.status_code == 201, response.text
    review = response.json()
    assert review["review_type"] == "DELIVERABLE_REVIEW"
    assert review["snapshot"]["artifact"]["sha256"]
    decision = client.post(f"/reviews/{review['id']}/decision", json={
        "expected_version": review["version"], "decision": "REJECT", "comment": "Needs an additional comparison."})
    assert decision.status_code == 200, decision.text
    after = client.get(f"/tasks/{task_id}").json()
    assert after["outcome"] == original_outcome
    assert next(r for r in after["reviews"] if r["id"] == review["id"])["status"] == "REJECTED"
