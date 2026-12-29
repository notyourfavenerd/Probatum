"""Canonical, versioned Probatum data contracts (v0.17).

Contracts are deliberately separate from API schemas and persistence adapters.
Extensible aggregate/snapshot records allow additive domain fields while all
stable integration fields remain typed and validated.
"""
from __future__ import annotations

from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from probatum.contracts.intent import IntentContract


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, validate_assignment=True)
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0",)
    schema_version: str = Field(default="1.0", pattern=r"^\d+\.\d+$")

    @model_validator(mode="after")
    def reject_unsupported_schema_version(self):
        supported = type(self).SUPPORTED_SCHEMA_VERSIONS
        if self.schema_version not in supported:
            raise ValueError(
                f"unsupported {type(self).__name__} schema_version {self.schema_version}; "
                f"this build supports {', '.join(supported)}"
            )
        return self


class ExtensibleContract(Contract):
    model_config = ConfigDict(extra="allow", frozen=True, validate_assignment=True)


class Ownership(Contract):
    tenant_id: str = Field(min_length=1, max_length=160)
    owner_user_id: str = Field(min_length=1, max_length=160)
    visibility: Literal["PRIVATE", "TENANT_SHARED"] = "PRIVATE"


class UserRecord(Contract):
    user_id: str = Field(min_length=1, max_length=160)
    email: str = Field(min_length=3, max_length=320)
    status: Literal["ACTIVE", "DISABLED", "PENDING"] = "ACTIVE"
    created_at: str


class TenantRecord(Contract):
    tenant_id: str = Field(min_length=1, max_length=160)
    display_name: str = Field(min_length=1, max_length=200)
    status: Literal["ACTIVE", "SUSPENDED", "DELETED"] = "ACTIVE"
    created_at: str


class Clarification(Contract):
    clarification_id: str = Field(min_length=1, max_length=160)
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str = Field(min_length=1, max_length=160)
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=8000)
    answered_by: str = Field(min_length=1, max_length=160)
    answered_at: str
    applies_to_contract_version: int = Field(ge=1)


class ContextRequirement(Contract):
    requirement_id: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=4000)
    mandatory: bool = True
    accepted_source_types: list[str] = Field(default_factory=list, max_length=32)
    freshness_max_age_seconds: int | None = Field(default=None, ge=0)
    privacy_classification: Literal["PUBLIC", "INTERNAL", "CONFIDENTIAL", "RESTRICTED"] = "INTERNAL"
    max_chars: int = Field(default=200_000, ge=1, le=2_000_000)
    fallback_behavior: str = "REPORT_LIMITATION"
    provenance_required: bool = True


class ContextRequirementSet(Contract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    requirement_set_id: str = Field(min_length=1, max_length=200)
    task_id: str = Field(min_length=1, max_length=160)
    intent_contract_ref: str = Field(min_length=1, max_length=200)
    intent_contract_version: int = Field(ge=1)
    requirements: list[ContextRequirement] = Field(default_factory=list, max_length=200)
    created_at: str
    task_family: str | None = Field(default=None, max_length=100)
    assurance_profile: str | None = Field(default=None, max_length=40)
    capability_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    skill_requirements: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    authorized_project_refs: list[str] = Field(default_factory=list, max_length=100)
    authorized_prior_task_refs: list[str] = Field(default_factory=list, max_length=100)
    authorized_memory_scopes: list[str] = Field(default_factory=list, max_length=10)
    max_total_chars: int = Field(default=120_000, ge=1, le=500_000)


class SourceRecord(ExtensibleContract):
    source_id: int | str | None = None
    task_id: str | None = None
    tenant_id: str | None = None
    owner_user_id: str | None = None
    kind: str = Field(min_length=1, max_length=80)
    ref: str = Field(min_length=1, max_length=4000)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    trust_class: str = Field(default="UNTRUSTED", max_length=80)
    extraction_status: str = Field(default="OK", max_length=80)
    flags: list[str] = Field(default_factory=list, max_length=100)
    retrieved_at: str | None = None
    published_at: str | None = None
    source_version: str | None = None
    chars: int | None = Field(default=None, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)
    text: str | None = None


class ContextManifest(ExtensibleContract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    created_at: str
    items: list[SourceRecord] = Field(default_factory=list, max_length=250)
    missing_items: list[str] = Field(default_factory=list, max_length=200)
    limitations: list[str] = Field(default_factory=list, max_length=200)
    context_coverage: dict[str, Any] = Field(default_factory=dict)
    source_retrieval: dict[str, Any] = Field(default_factory=dict)
    semantic_assessment: dict[str, Any] = Field(default_factory=dict)
    memory_retrieval: dict[str, Any] = Field(default_factory=dict)
    context_sufficiency: dict[str, Any] = Field(default_factory=dict)
    source_index_retrieval: dict[str, Any] = Field(default_factory=dict)
    sufficiency_disposition: Literal["SUFFICIENT", "SUFFICIENT_WITH_LIMITS", "INSUFFICIENT", "NEEDS_USER_INPUT"]


class ContextPacketSource(Contract):
    source_id: int | str
    ref: str = Field(min_length=1, max_length=4000)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    extraction_status: str
    char_start: int = Field(default=0, ge=0)
    char_end: int = Field(ge=0)

    @model_validator(mode="after")
    def valid_range(self):
        if self.char_end < self.char_start:
            raise ValueError("context packet range end precedes start")
        return self


class ContextPacket(Contract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    packet_id: str = Field(min_length=1, max_length=240)
    task_id: str = Field(min_length=1, max_length=160)
    manifest_id: str = Field(min_length=1, max_length=240)
    created_at: str
    source_ranges: list[ContextPacketSource] = Field(default_factory=list, max_length=250)
    total_chars: int = Field(default=0, ge=0)
    max_total_chars: int = Field(default=120_000, ge=1, le=500_000)
    truncated_source_ids: list[int | str] = Field(default_factory=list, max_length=250)
    requirement_mappings: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    fidelity_records: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    limitations: list[str] = Field(default_factory=list, max_length=200)


class Requirement(Contract):
    id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=4000)
    mandatory: bool = True
    expected_evidence: str | None = None
    testable: bool = True


class CompiledTaskSpecification(ExtensibleContract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    task_spec_id: str = Field(min_length=1, max_length=240)
    version: int = Field(ge=1)
    task_id: str = Field(min_length=1, max_length=160)
    intent_contract_ref: str = Field(min_length=1, max_length=200)
    intent_contract_version: int = Field(ge=1)
    execution_brief: str = Field(min_length=1, max_length=12000)
    brief: str = Field(min_length=1, max_length=12000)
    original_request: str = Field(min_length=1, max_length=12000)
    requirements: list[Requirement] = Field(default_factory=list, max_length=200)
    criteria: list[Requirement] = Field(default_factory=list, max_length=200)
    constraints: dict[str, Any] = Field(default_factory=dict)
    must_preserve: list[str] = Field(default_factory=list, max_length=200)
    prohibited_actions: list[str] = Field(default_factory=list, max_length=200)
    required_deliverables: list[str] = Field(default_factory=list, max_length=100)
    verification_expectations: list[str] = Field(default_factory=list, max_length=100)
    authorized_tools: list[str] = Field(default_factory=list, max_length=100)
    required_approvals: list[str] = Field(default_factory=list, max_length=100)
    assumptions: list[str] = Field(default_factory=list, max_length=100)
    clarifications: list[str] = Field(default_factory=list, max_length=100)
    limitations: list[str] = Field(default_factory=list, max_length=200)
    context_requirements: list[str] = Field(default_factory=list, max_length=200)
    fidelity_diff: dict[str, Any] = Field(default_factory=dict)
    assurance_profile_recommendation: str = "STANDARD"


class CapabilityManifest(ExtensibleContract):
    capability_id: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=80)
    kind: str = Field(min_length=1, max_length=40)
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    required_context: list[str] = Field(default_factory=list)
    required_capabilities: list[str] = Field(default_factory=list)
    tool_scopes: list[str] = Field(default_factory=list)
    risk_class: str = "LOW"
    side_effect_level: str = "NONE"
    supports_parallel: bool = False
    idempotent: bool = True
    timeout_seconds: int = Field(default=60, ge=1, le=3600)
    max_attempts: int = Field(default=3, ge=1, le=20)
    cost_class: str = "UNKNOWN"
    output_artifact_kinds: list[str] = Field(default_factory=list)
    assurance_tags: list[str] = Field(default_factory=list)
    enabled: bool = True


class ToolManifest(ExtensibleContract):
    tool_id: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=80)
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    output_schema: dict[str, Any] = Field(default_factory=dict)
    required_scopes: list[str] = Field(default_factory=list)
    access_class: Literal["READ", "WRITE"] = "READ"
    side_effect_level: str = "NONE"
    timeout_seconds: int = Field(default=30, ge=1, le=3600)
    rate_limit: dict[str, Any] = Field(default_factory=dict)
    cost_model: dict[str, Any] = Field(default_factory=dict)
    idempotent: bool = True
    reconciliation: str = "NONE"
    approval_required: bool = False
    secret_refs: list[str] = Field(default_factory=list)
    supported_task_families: list[str] = Field(default_factory=list)


class PlanNode(ExtensibleContract):
    id: str = Field(min_length=2, max_length=80)
    capability_id: str = Field(min_length=1, max_length=160)
    capability_version: str = Field(default="UNPINNED", min_length=1, max_length=80)
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    required: bool = True
    condition: dict[str, Any] | None = None
    status: str = "PENDING"
    attempts: int = Field(default=0, ge=0)
    error: str | None = None
    artifact_id: int | str | None = None
    idempotency_key: str | None = None


class ExecutionPlan(ExtensibleContract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "3.0")
    schema_version: str = Field(default="3.0", pattern=r"^\d+\.\d+$")
    plan_id: str = Field(min_length=1, max_length=240)
    plan_version: int = Field(default=1, ge=1)
    created_at: str
    plan_kind: str = ""
    task_family: str = "research_report"
    task_family_version: str | None = None
    assurance_profile: str = "STANDARD"
    max_nodes: int = Field(default=32, ge=1, le=256)
    max_attempts: int = Field(default=3, ge=1, le=20)
    max_parallel_nodes: int = Field(default=1, ge=1, le=32)
    composition_mode: str = "CAPABILITY_DAG"
    planning_mode: str = "RULE_BASED"
    planning_reason: str = ""
    planner: dict[str, Any] = Field(default_factory=dict)
    nodes: list[PlanNode] = Field(min_length=1, max_length=256)


class NodeExecutionResult(ExtensibleContract):
    node_id: str = Field(min_length=2, max_length=80)
    capability_id: str = Field(min_length=1, max_length=160)
    capability_version: str = Field(min_length=1, max_length=80)
    status: Literal["SUCCEEDED", "NEEDS_INPUT", "BLOCKED", "FAILED_RETRYABLE", "FAILED_FINAL"]
    attempt_count: int = Field(default=1, ge=1)
    input_artifact_ids: list[int | str] = Field(default_factory=list)
    output_artifact_id: int | str | None = None
    output_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    error: dict[str, Any] | None = None
    started_at: str | None = None
    finished_at: str | None = None


class ArtifactRecord(ExtensibleContract):
    artifact_id: int | str | None = None
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str | None = None
    node_id: str = Field(min_length=1, max_length=160)
    capability_id: str = "system"
    capability_version: str = "1.0"
    kind: str = Field(min_length=1, max_length=120)
    version: int = Field(default=1, ge=1)
    sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    content: str
    content_schema_version: str = "1.0"
    input_artifact_ids: list[int | str] = Field(default_factory=list)
    source_refs: list[int | str] = Field(default_factory=list)
    created_at: str | None = None


class CheckResult(ExtensibleContract):
    check_id: str = Field(min_length=1, max_length=160)
    check_type: Literal["VALIDATOR", "VERIFIER", "EVALUATOR", "BLIND", "AUDITOR", "ALIGNMENT"]
    subject_artifact_id: int | str | None = None
    subject_hash: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    status: Literal["PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE"]
    severity: Literal["INFO", "MINOR", "MAJOR", "BLOCKING"] = "INFO"
    findings: list[dict[str, Any]] = Field(default_factory=list)
    evidence_refs: list[int | str] = Field(default_factory=list)
    method: Literal["DETERMINISTIC", "MODEL", "HUMAN", "HYBRID"] = "DETERMINISTIC"
    independence: str = "NOT_APPLICABLE"
    limitations: list[str] = Field(default_factory=list)
    started_at: str | None = None
    finished_at: str | None = None


class VerificationResult(CheckResult):
    check_type: Literal["VERIFIER"] = "VERIFIER"


class EvaluationResult(CheckResult):
    check_type: Literal["EVALUATOR", "BLIND", "ALIGNMENT"] = "EVALUATOR"


class AuditResult(CheckResult):
    check_type: Literal["AUDITOR"] = "AUDITOR"


class AssuranceProfile(Contract):
    profile_id: str = Field(min_length=1, max_length=80)
    description: str = ""
    required_gates: list[str] = Field(default_factory=list, max_length=100)
    blind_required: bool = False
    minimum_independence: str = "NONE"


class OutcomeAssuranceRecord(ExtensibleContract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.1", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    task_id: str = Field(min_length=1, max_length=160)
    final_status: str
    assurance_profile: str = "STANDARD"
    required_gates: list[str] = Field(default_factory=list)
    checks_run: list[dict[str, Any]] = Field(default_factory=list)
    status_reasons: list[str] = Field(default_factory=list)


class MemoryRecord(ExtensibleContract):
    id: str = Field(min_length=1, max_length=160)
    owner_id: str = Field(min_length=1, max_length=160)
    tenant_id: str | None = None
    scope: Literal["USER", "PROJECT", "WORKFLOW"]
    label: str = Field(min_length=1, max_length=240)
    content: str
    tags: list[str] = Field(default_factory=list, max_length=100)
    status: str = "ACTIVE"
    version: int = Field(default=1, ge=1)
    provenance: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None
    updated_at: str | None = None
    last_verified_at: str | None = None
    expires_at: str | None = None
    scope_ref: str | None = None
    freshness_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class SkillManifest(ExtensibleContract):
    SUPPORTED_SCHEMA_VERSIONS: ClassVar[tuple[str, ...]] = ("1.0", "2.0")
    schema_version: str = Field(default="2.0", pattern=r"^\d+\.\d+$")
    skill_id: str = Field(min_length=1, max_length=160)
    name: str = Field(min_length=1, max_length=240)
    version: int = Field(ge=1)
    owner_id: str = Field(min_length=1, max_length=160)
    description: str = ""
    task_family: str = "research_report"
    assurance_profile: str = "STANDARD"
    workflow_graph: dict[str, Any]
    capability_refs: list[tuple[str, str]] = Field(default_factory=list)
    tool_permissions: list[str] = Field(default_factory=list)
    approval_status: str = "DRAFT"


class JobRecord(ExtensibleContract):
    id: str = Field(min_length=1, max_length=160)
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str | None = None
    status: str
    attempts: int = Field(default=0, ge=0)
    idempotency_key: str = Field(min_length=1, max_length=240)
    worker_id: str | None = None
    lease_until: str | None = None
    lease_token: str | None = None
    lease_generation: int = Field(default=0, ge=0)
    heartbeat_at: str | None = None
    run_after: str | None = None
    max_attempts: int = Field(default=5, ge=1, le=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    created_at: str
    updated_at: str


class WorkerLease(Contract):
    job_id: str = Field(min_length=1, max_length=160)
    worker_id: str = Field(min_length=1, max_length=160)
    lease_token: str = Field(min_length=1, max_length=240)
    lease_generation: int = Field(ge=1)
    lease_until: str
    heartbeat_at: str | None = None


class HumanReview(ExtensibleContract):
    id: str = Field(min_length=1, max_length=160)
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str | None = None
    owner_id: str = Field(min_length=1, max_length=160)
    review_type: str
    status: str
    title: str = Field(min_length=1, max_length=200)
    instructions: str = ""
    snapshot: dict[str, Any]
    snapshot_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=240)
    task_version: int = Field(ge=0)
    version: int = Field(default=1, ge=1)


class ToolGrant(ExtensibleContract):
    """Immutable record of a user's explicit, task-scoped tool consent."""
    grant_id: str = Field(min_length=1, max_length=160)
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str = Field(min_length=1, max_length=160)
    owner_id: str = Field(min_length=1, max_length=160)
    tool_id: str = Field(min_length=1, max_length=160)
    tool_version: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1, max_length=30)
    status: Literal["GRANTED", "REVOKED"]
    granted_by: str = Field(min_length=1, max_length=160)
    created_at: str
    expires_at: str | None = None
    revoked_at: str | None = None
    reason: str = Field(default="", max_length=1000)


class ToolAction(ExtensibleContract):
    action_id: str = Field(min_length=1, max_length=160)
    task_id: str = Field(min_length=1, max_length=160)
    tool_id: str = Field(min_length=1, max_length=160)
    tool_version: str = Field(min_length=1, max_length=80)
    scope: str = Field(min_length=1, max_length=200)
    status: Literal["STARTED", "SUCCEEDED", "FAILED", "UNKNOWN"]
    idempotency_key: str = Field(min_length=1, max_length=240)
    authorized_by: str | None = None
    user_grant_id: str | None = Field(default=None, max_length=160)
    approval_ref: str | None = None
    request_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    result_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    error_type: str | None = None
    started_at: str
    finished_at: str | None = None
    reconciliation_status: str = "NOT_REQUIRED"
    cost_units: int = Field(default=0, ge=0)
    cost_unit: str = Field(default="unit", min_length=1, max_length=40)
    provider: str | None = Field(default=None, max_length=120)


class TaskEvent(Contract):
    task_id: str = Field(min_length=1, max_length=160)
    sequence: int = Field(ge=1)
    event_type: str = Field(min_length=1, max_length=120)
    actor_type: str = Field(min_length=1, max_length=80)
    actor_id: str = Field(min_length=1, max_length=160)
    payload: dict[str, Any] = Field(default_factory=dict)
    previous_hash: str = Field(pattern=r"^(GENESIS|[a-fA-F0-9]{64})$")
    event_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    at: str


class TaskPayload(ExtensibleContract):
    """Typed task-domain projection; extension data is preserved, never dropped."""
    contract: IntentContract | None = None
    manifest: ContextManifest | None = None
    context_requirement_set: ContextRequirementSet | None = None
    context_packet: ContextPacket | None = None
    spec: CompiledTaskSpecification | None = None
    plan: ExecutionPlan | None = None
    assurance_record: OutcomeAssuranceRecord | None = None
    oar: OutcomeAssuranceRecord | None = None


class TaskRecord(ExtensibleContract):
    task_id: str = Field(min_length=1, max_length=160)
    tenant_id: str = Field(min_length=1, max_length=160)
    owner_id: str = Field(min_length=1, max_length=160)
    original_request: str = Field(min_length=1, max_length=12000)
    state: str = Field(min_length=1, max_length=80)
    version: int = Field(ge=1)
    visibility: Literal["PRIVATE", "TENANT_SHARED"] = "PRIVATE"
    contract: IntentContract | None = None
    manifest: ContextManifest | None = None
    context_requirement_set: ContextRequirementSet | None = None
    context_packet: ContextPacket | None = None
    spec: CompiledTaskSpecification | None = None
    plan: ExecutionPlan | None = None
    assurance_record: OutcomeAssuranceRecord | None = None
    oar: OutcomeAssuranceRecord | None = None

    @model_validator(mode="before")
    @classmethod
    def derive_legacy_tenant(cls, value):
        if isinstance(value, dict) and not value.get("tenant_id") and value.get("owner_id"):
            value = {**value, "tenant_id": f"tenant:{value['owner_id']}"}
        return value


class TaskAggregateUpdate(Contract):
    task_id: str = Field(min_length=1, max_length=160)
    expected_version: int = Field(ge=1)
    state: str = Field(min_length=1, max_length=80)
    payload: TaskPayload
    reason: str = Field(min_length=1, max_length=1000)


# A concise registry is useful to migration checks, diagnostics and API tooling.
CONTRACT_TYPES: dict[str, type[BaseModel]] = {
    cls.__name__: cls for cls in (
        Ownership, UserRecord, TenantRecord, Clarification, ContextRequirement,
        ContextRequirementSet, SourceRecord, ContextManifest, ContextPacketSource,
        ContextPacket, Requirement, CompiledTaskSpecification, CapabilityManifest,
        ToolManifest, PlanNode, ExecutionPlan, NodeExecutionResult, ArtifactRecord,
        IntentContract, CheckResult, VerificationResult, EvaluationResult, AuditResult,
        AssuranceProfile, OutcomeAssuranceRecord, MemoryRecord, SkillManifest,
        JobRecord, WorkerLease, HumanReview, ToolGrant, ToolAction, TaskEvent, TaskPayload,
        TaskRecord, TaskAggregateUpdate,
    )
}


def contract_schema_catalogue() -> list[dict[str, str]]:
    """Describe schema, serialization, compatibility and migration policy.

    No v0.17 contract silently interprets a future schema. A breaking contract
    change requires a version bump and an explicit migration/adapter; additive
    optional changes are allowed only where the type is intentionally
    extensible. All persisted representations use Pydantic JSON serialization.
    """
    rows: list[dict[str, str]] = []
    for name, model in sorted(CONTRACT_TYPES.items()):
        fields = getattr(model, "model_fields", {})
        version = fields["schema_version"].default if "schema_version" in fields else "1.0"
        extra_policy = getattr(model, "model_config", {}).get("extra", "forbid")
        extensible = extra_policy == "allow"
        rows.append({
            "contract": name,
            "schema_version": str(version),
            "supported_schema_versions": ",".join(getattr(model, "SUPPORTED_SCHEMA_VERSIONS", (str(version),))),
            "serialization_format": "pydantic-json",
            "unknown_fields": "preserve" if extensible else "reject",
            "backward_compatibility": (
                "same-major additive optional fields; preserve declared extensions"
                if extensible else
                "strict schema; incompatible shape changes require an explicit versioned adapter"
            ),
            "migration_behavior": (
                "explicit schema adapter required for version changes; unknown future versions rejected"
            ),
        })
    return rows
