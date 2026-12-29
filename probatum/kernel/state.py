"""Task lifecycle state machine.

Lifecycle state is separate from the computed outcome. State transitions are
centralised here so API handlers, workers and recovery code share one policy.
"""
from enum import StrEnum


class TaskState(StrEnum):
    RECEIVED = "RECEIVED"
    GATEWAY_RECORDED = "GATEWAY_RECORDED"
    INTENT_DRAFTED = "INTENT_DRAFTED"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    INTENT_CONFIRMED = "INTENT_CONFIRMED"
    CONTEXT_COLLECTING = "CONTEXT_COLLECTING"
    CONTEXT_INSUFFICIENT = "CONTEXT_INSUFFICIENT"
    CONTEXT_READY = "CONTEXT_READY"
    COMPILED = "COMPILED"
    PLANNED = "PLANNED"
    PLAN_VALIDATED = "PLAN_VALIDATED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PAUSED_RETRYABLE = "PAUSED_RETRYABLE"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    WAITING_FOR_EXTERNAL = "WAITING_FOR_EXTERNAL"
    ASSEMBLED = "ASSEMBLED"
    ASSURING = "ASSURING"
    REPAIR_PENDING = "REPAIR_PENDING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    FINALIZED = "FINALIZED"


ORDER = {
    "RECEIVED": {"GATEWAY_RECORDED"},
    "GATEWAY_RECORDED": {"INTENT_DRAFTED"},
    "INTENT_DRAFTED": {"CLARIFICATION_REQUIRED", "INTENT_CONFIRMED"},
    "CLARIFICATION_REQUIRED": {"INTENT_DRAFTED", "WAITING_FOR_USER"},
    "WAITING_FOR_USER": {"INTENT_DRAFTED", "FINALIZED"},
    "INTENT_CONFIRMED": {"CONTEXT_COLLECTING"},
    "CONTEXT_COLLECTING": {"CONTEXT_READY", "CONTEXT_INSUFFICIENT"},
    "CONTEXT_INSUFFICIENT": {"CONTEXT_COLLECTING", "FINALIZED"},
    "CONTEXT_READY": {"COMPILED"},
    "COMPILED": {"PLANNED"},
    "PLANNED": {"PLAN_VALIDATED"},
    "PLAN_VALIDATED": {"QUEUED", "RUNNING", "WAITING_FOR_APPROVAL"},
    "QUEUED": {"RUNNING", "FINALIZED"},
    "RUNNING": {"PAUSED_RETRYABLE", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL", "ASSEMBLED"},
    "PAUSED_RETRYABLE": {"RUNNING", "FINALIZED"},
    "WAITING_FOR_USER": {"RUNNING", "FINALIZED"},
    "WAITING_FOR_APPROVAL": {"RUNNING", "FINALIZED"},
    "WAITING_FOR_REVIEW": {"RUNNING", "ASSURING", "FINALIZED"},
    "WAITING_FOR_EXTERNAL": {"RUNNING", "FINALIZED"},
    "ASSEMBLED": {"ASSURING"},
    "ASSURING": {"REPAIR_PENDING", "REVIEW_REQUIRED", "FINALIZED", "PAUSED_RETRYABLE", "WAITING_FOR_REVIEW"},
    "REPAIR_PENDING": {"RUNNING", "ASSURING", "FINALIZED"},
    "REVIEW_REQUIRED": {"REPAIR_PENDING", "FINALIZED"},
    "FINALIZED": set(),
}


class IllegalTransition(Exception):
    pass


class Task:
    def __init__(self, task_id: str):
        self.task_id, self.state, self.events = task_id, "RECEIVED", []

    def move(self, to: str, reason: str) -> None:
        if self.state not in ORDER:
            raise IllegalTransition(f"unknown current state {self.state}")
        allowed = ORDER[self.state]
        # Early terminal exits must be explicit and auditable.
        if to == "FINALIZED" and to not in allowed:
            if not reason.startswith(("stop:", "failed:", "blocked:", "cancelled:", "expired:", "partial:")):
                raise IllegalTransition(f"{self.state} -> {to}: terminal transition needs an explicit reason")
        elif to not in allowed:
            raise IllegalTransition(f"{self.state} -> {to}")
        self.events.append((self.state, to, reason))
        self.state = to
