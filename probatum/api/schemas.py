"""Request bodies for the HTTP API."""
from typing import Literal

from pydantic import BaseModel, Field


class File(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2_000_000, pattern=r"\S")


class Finalize(BaseModel):
    missing: list[str] = Field(default_factory=list, max_length=10)
    include_memory: bool = False
    # Explicit choice to answer from model reasoning alone.
    without_sources: bool = False
    memory_scopes: list[Literal["USER", "PROJECT", "WORKFLOW"]] = Field(default_factory=lambda: ["USER"], max_length=3)
    memory_scope_refs: dict[Literal["PROJECT", "WORKFLOW"], str] = Field(default_factory=dict)


class MemoryCreate(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=20_000)
    scope: Literal["USER", "PROJECT", "WORKFLOW"] = "USER"
    scope_ref: str | None = Field(default=None, max_length=160)
    tags: list[str] = Field(default_factory=list, max_length=30)
    expires_at: str | None = None
    freshness_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    source_task_id: str | None = Field(default=None, max_length=80)
    source_hash: str | None = Field(default=None, max_length=128)


class MemoryUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    content: str | None = Field(default=None, min_length=1, max_length=20_000)
    tags: list[str] | None = Field(default=None, max_length=30)
    status: Literal["ACTIVE", "STALE", "SUPERSEDED", "DISPUTED"] | None = None
    scope_ref: str | None = Field(default=None, max_length=160)
    expires_at: str | None = None
    freshness_ttl_days: int | None = Field(default=None, ge=1, le=3650)


class MemorySearch(BaseModel):
    query: str = Field(min_length=1, max_length=8000)
    limit: int = Field(default=5, ge=1, le=30)
    scopes: list[Literal["USER", "PROJECT", "WORKFLOW"]] = Field(default_factory=lambda: ["USER"], max_length=3)
    scope_refs: dict[Literal["PROJECT", "WORKFLOW"], str] = Field(default_factory=dict)


class MemoryConflictResolution(BaseModel):
    resolution: Literal["KEEP_NEW", "KEEP_EXISTING", "KEEP_BOTH", "MARK_BOTH_STALE", "DISMISS"]


class RunOpts(BaseModel):
    demo_fault: Literal["unsupported_claim", "source_unavailable"] | None = None


class Name(BaseModel):
    name: str | None = Field(default=None, max_length=120)


class Confirm(BaseModel):
    version: int


class Register(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=256)


class Login(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class ProjectSourceCreate(BaseModel):
    filename: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=200_000, pattern=r"\S")


class ContextRetrieve(BaseModel):
    query: str = Field(min_length=1, max_length=8000)
    limit: int = Field(default=8, ge=1, le=30)
    include_task_sources: bool = True
    project_ref: str | None = Field(default=None, min_length=1, max_length=160)
    # Cross-task retrieval is never implicit; callers must list exact task IDs.
    task_refs: list[str] = Field(default_factory=list, max_length=10)


class ToolGrantCreate(BaseModel):
    tool_id: str = Field(min_length=1, max_length=160)
    scopes: list[str] = Field(min_length=1, max_length=30)
    confirm: Literal[True]
    expires_in_seconds: int = Field(default=2_592_000, ge=3600, le=7_776_000)
    reason: str = Field(default="User explicitly enabled this tool for the task.", max_length=1000)


class ToolGrantRevoke(BaseModel):
    reason: str = Field(default="User revoked this tool permission.", max_length=1000)


class TaskPause(BaseModel):
    reason: str = Field(default="User requested a review checkpoint.", min_length=1, max_length=1000)
    title: str = Field(default="Execution checkpoint review", min_length=1, max_length=200)
    instructions: str = Field(default="Review the execution checkpoint and approve or reject continuation.", max_length=4000)


class ReviewCreate(BaseModel):
    title: str = Field(default="Review completed deliverable", min_length=1, max_length=200)
    instructions: str = Field(default="Review the completed output against the confirmed intent and record your decision.", max_length=4000)


class ReviewDecision(BaseModel):
    expected_version: int = Field(ge=1)
    decision: Literal["APPROVE", "REJECT"]
    comment: str = Field(default="", max_length=4000)


class SourceRevocation(BaseModel):
    reason: str = Field(default="Source owner requested deletion and propagation of saved copies.", max_length=1000)


class DeleteAccountData(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    current_password: str = Field(min_length=1, max_length=256)
    confirm: Literal[True]



class UsageLimitUpdate(BaseModel):
    resource: Literal["model_calls", "model_tokens", "job_enqueues", "storage_bytes", "provider_cost", "tool_cost", "retrieval_units"]
    limit: int = Field(ge=0, le=10_000_000_000)
    window_seconds: int = Field(default=86400, ge=3600, le=86400)


class PasswordRecovery(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    recovery_code: str = Field(min_length=8, max_length=128)
    new_password: str = Field(min_length=12, max_length=256)


class PasswordChange(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class RecoveryCodeRotation(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)


class TenantMemberAdd(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: Literal["ADMIN", "MEMBER", "VIEWER"] = "MEMBER"


class TenantMemberRole(BaseModel):
    role: Literal["ADMIN", "MEMBER", "VIEWER"]


class TaskSharing(BaseModel):
    visibility: Literal["PRIVATE", "TENANT_SHARED"]


class ProjectMemberAdd(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: Literal["EDITOR", "VIEWER"] = "VIEWER"
