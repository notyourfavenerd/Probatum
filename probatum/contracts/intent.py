"""Versioned, immutable intent contract: the authoritative user-outcome definition."""
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class IntentStatus(str, Enum):
    DRAFT = "DRAFT"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    CONFIRMED = "CONFIRMED"
    CONFLICTED = "CONFLICTED"
    CANCELLED = "CANCELLED"


class Criterion(Strict):
    id: str
    text: str = Field(min_length=1)
    mandatory: bool = True
    expected_evidence: str | None = None
    testable: bool = True


class IntentContract(Strict):
    schema_version: str = "2.0"
    contract_id: str = ""
    version: int = 1
    task_id: str
    original_request: str = Field(min_length=1)
    original_request_hash: str = ""
    desired_outcome: str = ""
    acceptance_criteria: tuple[Criterion, ...] = ()
    constraints: dict[str, Any] = Field(default_factory=dict)
    must_preserve: tuple[str, ...] = ()
    prohibited_actions: tuple[str, ...] = ()
    required_deliverables: tuple[str, ...] = ()
    verification_expectations: tuple[str, ...] = ()
    authorized_tools: tuple[str, ...] = ()
    required_approvals: tuple[str, ...] = ()
    clarification_answers: tuple[str, ...] = ()
    decision_critical_unknowns: tuple[str, ...] = ()
    permitted_assumptions: tuple[str, ...] = ()
    intent_status: IntentStatus = IntentStatus.DRAFT
    confirmed_by: str | None = None
    confirmed_at: str | None = None
    confirmed_version: int | None = None

    @model_validator(mode="after")
    def confirmed_means_complete(self):
        if self.schema_version != "2.0":
            raise ValueError(f"unsupported IntentContract schema_version {self.schema_version}; this build supports 2.0")
        if self.intent_status is IntentStatus.CONFIRMED:
            if not self.desired_outcome or not self.acceptance_criteria:
                raise ValueError("CONFIRMED needs an outcome and acceptance criteria")
            if self.decision_critical_unknowns:
                raise ValueError("CONFIRMED cannot carry decision-critical unknowns")
            if not self.confirmed_by or not self.confirmed_at:
                raise ValueError("CONFIRMED needs confirmation actor and timestamp")
            if self.confirmed_version != self.version:
                raise ValueError("confirmation must match the current contract version")
        return self
