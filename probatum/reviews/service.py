"""Human review and approval service.

A review is an immutable snapshot with a versioned, single-use decision. Review
records do not themselves prove the reviewed material is correct; they capture
who reviewed exactly which task/plan/artifact snapshot and what they decided.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from probatum.kernel.store import Conflict, Store


class ReviewManager:
    def __init__(self, store: Store, owner_id: str):
        self.store, self.owner_id = store, owner_id

    def request_plan_approval(self, task: dict) -> dict:
        plan = task.get("plan") or {}
        contract = task.get("contract") or {}
        spec = task.get("spec") or {}
        snapshot = {
            "task_id": task["task_id"],
            "original_request": task.get("original_request", ""),
            "intent_contract": contract,
            "compiled_spec": spec,
            "plan": plan,
            "plan_sha256": hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "required_approvals": list(spec.get("required_approvals", [])),
            "review_boundary": "Approval authorizes this exact plan version only. Any change to the intent contract or plan requires a new review.",
        }
        contract_version = contract.get("version")
        plan_id = plan.get("plan_id")
        key = f"plan-approval:{plan_id}:contract:{contract_version}"
        return self.store.create_review_request(
            "rev_" + uuid.uuid4().hex[:20], task["task_id"], self.owner_id,
            "PLAN_APPROVAL", "Approve this execution plan",
            "Review the user-confirmed objective, required approvals, planned capabilities and dependency graph. Approving permits Probatum to execute this exact plan; rejecting blocks this run.",
            snapshot, key, task_version=int(task.get("version", 0)),
            contract_version=int(contract_version) if contract_version is not None else None,
            plan_id=str(plan_id) if plan_id else None)


    def request_execution_intervention(self, task: dict, control: dict) -> dict:
        """Create an immutable review for the most recent fully committed DAG boundary."""
        plan = task.get("plan") or {}
        if not plan.get("plan_id"):
            raise ValueError("an execution plan is required for an intervention review")
        artifacts = self.store.artifacts(task["task_id"], latest_only=False)
        # Keep the hash-bound checkpoint schema identical to the verifier in Store.
        # Human-readable labels live beside it so presentation metadata cannot alter
        # the integrity boundary or make an otherwise valid review impossible to decide.
        checkpoint = {
            "plan_id": plan.get("plan_id"),
            "plan_version": plan.get("plan_version"),
            "nodes": [{"id": n.get("id"), "status": n.get("status"),
                       "attempts": n.get("attempts", 0), "artifact_id": n.get("artifact_id")}
                      for n in plan.get("nodes", [])],
            "artifacts": [{"artifact_id": int(a["artifact_id"]), "node_id": a["node_id"],
                           "kind": a["kind"], "version": int(a["version"]), "sha256": a["sha256"]}
                          for a in artifacts],
        }
        checkpoint_display = [{
            "id": n.get("id"),
            "label": n.get("description") or n.get("label") or n.get("capability_id") or n.get("id"),
            "description": n.get("description"),
            "capability_id": n.get("capability_id"),
            "status": n.get("status"),
            "attempts": n.get("attempts", 0),
            "artifact_id": n.get("artifact_id"),
        } for n in plan.get("nodes", [])]
        checkpoint_sha = hashlib.sha256(json.dumps(checkpoint, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        plan_sha = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        snapshot = {
            "task_id": task["task_id"], "original_request": task.get("original_request", ""),
            "intent_contract": task.get("contract"), "compiled_spec": task.get("spec"),
            "plan_sha256": plan_sha, "plan_id": plan.get("plan_id"),
            "checkpoint": {**checkpoint, "sha256": checkpoint_sha},
            "checkpoint_display": checkpoint_display,
            "pause_reason": str(control.get("reason") or "User requested a review checkpoint."),
            "completed_nodes": [n["id"] for n in checkpoint["nodes"] if n["status"] == "SUCCEEDED"],
            "pending_nodes": [n["id"] for n in checkpoint["nodes"] if n["status"] in {"PENDING", "READY", "FAILED_RETRYABLE"}],
            "review_boundary": "This review is at a safe DAG boundary. No capability node was interrupted mid-call. Approval resumes the same immutable plan from this checkpoint; rejection blocks this run.",
        }
        key = f"execution-intervention:{plan.get('plan_id')}:{checkpoint_sha}"
        return self.store.create_review_request(
            "rev_" + uuid.uuid4().hex[:20], task["task_id"], self.owner_id,
            "EXECUTION_INTERVENTION", str(control.get("title") or "Execution checkpoint review"),
            str(control.get("instructions") or "Review the current execution state and approve or reject continuation."),
            snapshot, key, task_version=int(task.get("version", 0)),
            contract_version=int((task.get("contract") or {}).get("version", 0)),
            plan_id=str(plan.get("plan_id")))

    def request_assurance_intervention(self, task: dict, control: dict, stage: str) -> dict:
        """Create an immutable review at a completed assurance-stage boundary."""
        plan = task.get("plan") or {}
        if not plan.get("plan_id"):
            raise ValueError("an execution plan is required for an assurance intervention")
        artifacts = self.store.artifacts(task["task_id"], latest_only=False)
        checkpoint = {
            "phase": "ASSURANCE",
            "stage": str(stage),
            "plan_id": plan.get("plan_id"),
            "plan_version": plan.get("plan_version"),
            "artifacts": [{"artifact_id": int(a["artifact_id"]), "node_id": a["node_id"],
                           "kind": a["kind"], "version": int(a["version"]), "sha256": a["sha256"]}
                          for a in artifacts],
        }
        checkpoint_sha = hashlib.sha256(json.dumps(checkpoint, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        plan_sha = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        snapshot = {
            "task_id": task["task_id"], "original_request": task.get("original_request", ""),
            "intent_contract": task.get("contract"), "compiled_spec": task.get("spec"),
            "plan_sha256": plan_sha, "plan_id": plan.get("plan_id"),
            "assurance_checkpoint": {**checkpoint, "sha256": checkpoint_sha},
            "pause_reason": str(control.get("reason") or "User requested an assurance review."),
            "review_boundary": "This review is at a completed assurance-stage boundary. No validator or evaluator call was interrupted. Approval resumes assurance from the persisted artifacts; rejection blocks the task.",
        }
        key = f"assurance-intervention:{plan.get('plan_id')}:{checkpoint_sha}"
        return self.store.create_review_request(
            "rev_" + uuid.uuid4().hex[:20], task["task_id"], self.owner_id,
            "ASSURANCE_INTERVENTION", str(control.get("title") or "Review assurance checkpoint"),
            str(control.get("instructions") or "Review the completed assurance checks and approve or reject continuation."),
            snapshot, key, task_version=int(task.get("version", 0)),
            contract_version=int((task.get("contract") or {}).get("version", 0)),
            plan_id=str(plan.get("plan_id")))

    def request_deliverable_review(self, task_id: str, title: str = "Review completed deliverable",
                                   instructions: str = "Review the completed output against the confirmed intent and record your decision.") -> dict:
        task = self.store.get(task_id, self.owner_id)
        artifacts = self.store.artifacts(task_id, latest_only=True)
        assurance = next((a for a in artifacts if a["node_id"] == "assurance_record"), None)
        if not assurance:
            raise ValueError("a completed assurance record is required before requesting deliverable review")
        snapshot = {
            "task_id": task_id, "original_request": task.get("original_request"),
            "intent_contract": task.get("contract"), "final_status": task.get("outcome"),
            "artifact": {"artifact_id": assurance["artifact_id"], "node_id": assurance["node_id"],
                         "kind": assurance["kind"], "version": assurance["version"], "sha256": assurance["sha256"],
                         "content": json.loads(assurance["content"])},
            "review_boundary": "This review is bound to the immutable artifact hash shown here. It does not modify the automated assurance result.",
        }
        key = f"deliverable-review:{assurance['sha256']}"
        return self.store.create_review_request(
            "rev_" + uuid.uuid4().hex[:20], task_id, self.owner_id,
            "DELIVERABLE_REVIEW", title, instructions, snapshot, key,
            task_version=int(task.get("version", 0)),
            contract_version=int((task.get("contract") or {}).get("version", 0)),
            plan_id=(task.get("plan") or {}).get("plan_id"), artifact_id=int(assurance["artifact_id"]))

    def list(self, task_id: str | None = None, status: str | None = None) -> list[dict]:
        return self.store.review_requests(self.owner_id, task_id, status)

    def get(self, review_id: str) -> dict:
        return self.store.review_request(review_id, self.owner_id)

    def decide(self, review_id: str, expected_version: int, decision: str, comment: str = "") -> dict:
        review = self.store.review_request(review_id, self.owner_id)
        # A client may safely retry a decision after losing the HTTP response.
        # The decision is single-use, but repeating the same decision is idempotent.
        if review["status"] != "PENDING":
            if review.get("decision") == decision and expected_version in {review["version"] - 1, review["version"]}:
                return review
            raise Conflict("review request is already resolved")
        # Re-check the immutable snapshot hash before accepting any human decision.
        snapshot_hash = hashlib.sha256(json.dumps(review["snapshot"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if snapshot_hash != review["snapshot_sha256"]:
            raise RuntimeError("review snapshot integrity check failed")
        if review["review_type"] in {"PLAN_APPROVAL", "EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"}:
            task = self.store.get(review["task_id"], self.owner_id)
            expected_state = "WAITING_FOR_APPROVAL" if review["review_type"] == "PLAN_APPROVAL" else "WAITING_FOR_REVIEW"
            active_field = {"PLAN_APPROVAL": "approval_review_id", "EXECUTION_INTERVENTION": "execution_review_id",
                            "ASSURANCE_INTERVENTION": "assurance_review_id"}[review["review_type"]]
            if task.get("state") != expected_state:
                raise ValueError("the task is no longer waiting for this review")
            if task.get(active_field) != review_id:
                raise ValueError("this review is not the active gate for the task")
            current_plan = task.get("plan") or {}
            if current_plan.get("plan_id") != review.get("plan_id"):
                raise ValueError("the task plan changed after this review was requested")
            current_hash = hashlib.sha256(json.dumps(current_plan, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
            if current_hash != review["snapshot"].get("plan_sha256"):
                raise ValueError("the execution plan no longer matches the reviewed snapshot")
        return self.store.decide_review_request(review_id, self.owner_id, expected_version, decision, comment)
