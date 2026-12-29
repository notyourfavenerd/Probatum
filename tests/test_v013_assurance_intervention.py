from __future__ import annotations

import hashlib
import json

import pytest

from probatum.assurance.controller import Assurance
from probatum.context.manager import Context
from probatum.intent.intake import Intake
from probatum.kernel.store import Conflict, Store
from probatum.orchestration.orchestrator import Orchestrator
from probatum.reviews.service import ReviewManager
from probatum.workers.service import TaskWorker
from tests.fakes import Evaluator, Producer, TEXT


def _assembled(tmp_path, name="assurance-intervention"):
    store = Store(str(tmp_path / f"{name}.db"))
    model = Producer()
    intake = Intake(store, model)
    task_id = intake.receive("Compare the project tools and explain their cost and limitations.", "owner-a")
    draft = intake.draft(task_id)
    intake.confirm(task_id, draft["version"])
    Context(store, None).add_file(task_id, "notes.txt", TEXT)
    Context(store, None).finalize(task_id)
    result = Orchestrator(store, model).run(task_id)
    assert result["state"] == "ASSEMBLED"
    return store, model, task_id


def _pause_after(assurer, store, task_id, target_node):
    original = assurer._put
    requested = {"done": False}

    def wrapped(tid, node, kind, content):
        original(tid, node, kind, content)
        if tid == task_id and node == target_node and not requested["done"]:
            requested["done"] = True
            store.request_task_pause(task_id, "owner-a", reason=f"Please review {target_node}.",
                                     title=f"Review {target_node}",
                                     instructions="Inspect this completed assurance stage before continuing.")
    assurer._put = wrapped
    return requested


def test_assurance_stage_can_pause_and_resume_after_exact_approved_artifact_checkpoint(tmp_path):
    store, model, task_id = _assembled(tmp_path)
    assurer = Assurance(store, model, Evaluator())
    requested = _pause_after(assurer, store, task_id, "evidence_reconciliation")

    paused = assurer.run(task_id)
    assert requested["done"] is True
    assert paused["state"] == "WAITING_FOR_REVIEW"
    assert paused["assurance_stage"] == "evidence_reconciliation"
    review = store.review_request(paused["assurance_review_id"], "owner-a")
    assert review["review_type"] == "ASSURANCE_INTERVENTION"
    assert review["status"] == "PENDING"
    checkpoint = review["snapshot"]["assurance_checkpoint"]
    assert checkpoint["stage"] == "evidence_reconciliation"
    assert any(a["node_id"] == "evidence_reconciliation" for a in checkpoint["artifacts"])

    approved = ReviewManager(store, "owner-a").decide(review["id"], review["version"],
                                                       "APPROVE", "Reconciliation checkpoint reviewed.")
    assert approved["status"] == "APPROVED"

    # The durable worker must route an approved assurance pause back to Assurance,
    # not to the execution orchestrator.
    worker = TaskWorker(store, model, Evaluator())
    resumed = worker._execute_task({"task_id": task_id, "payload": {"kind": "TASK_RUN"}})
    assert resumed["state"] == "FINALIZED"
    assert resumed["assurance_review_id"] is None
    assert resumed["last_assurance_review_id"] == review["id"]
    assert any(a["node_id"] == "assurance_record" for a in store.artifacts(task_id))


def test_assurance_intervention_rejection_blocks_the_task(tmp_path):
    store, model, task_id = _assembled(tmp_path, "assurance-reject")
    assurer = Assurance(store, model, Evaluator())
    _pause_after(assurer, store, task_id, "support_1")
    paused = assurer.run(task_id)
    assert paused["state"] == "WAITING_FOR_REVIEW"
    review = store.review_request(paused["assurance_review_id"], "owner-a")
    rejected = ReviewManager(store, "owner-a").decide(review["id"], review["version"],
                                                       "REJECT", "The citation check needs investigation.")
    assert rejected["status"] == "REJECTED"
    final = store.get(task_id, "owner-a")
    assert final["state"] == "FINALIZED"
    assert final["outcome"] == "BLOCKED"
    assert final["assurance_review_rejection"]["review_id"] == review["id"]


def test_assurance_checkpoint_cannot_be_approved_after_artifact_set_changes(tmp_path):
    store, model, task_id = _assembled(tmp_path, "assurance-tamper")
    assurer = Assurance(store, model, Evaluator())
    _pause_after(assurer, store, task_id, "evidence_reconciliation")
    paused = assurer.run(task_id)
    review = store.review_request(paused["assurance_review_id"], "owner-a")

    store.add_artifact(task_id, "tamper_probe", "diagnostic", json.dumps({"changed": True}))
    with pytest.raises((Conflict, ValueError)):
        ReviewManager(store, "owner-a").decide(review["id"], review["version"],
                                                "APPROVE", "This should fail due to snapshot change.")
    assert store.review_request(review["id"], "owner-a")["status"] == "PENDING"


def test_pause_request_is_rejected_outside_execution_or_assurance(tmp_path):
    store, model, task_id = _assembled(tmp_path, "pause-state")
    Assurance(store, model, Evaluator()).run(task_id)
    with pytest.raises(Conflict):
        store.request_task_pause(task_id, "owner-a")
