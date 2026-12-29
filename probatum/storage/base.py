from __future__ import annotations
from typing import Any, Protocol
from pydantic import BaseModel, ConfigDict, Field


class ObjectRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    object_id: str = Field(min_length=1, max_length=256)
    key: str = Field(min_length=1, max_length=1024)
    tenant_id: str = Field(min_length=1, max_length=160)
    owner_id: str = Field(min_length=1, max_length=160)
    kind: str = Field(min_length=1, max_length=80)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(ge=0)
    content_type: str = "application/octet-stream"
    created_at: str
    retention_until: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ObjectStore(Protocol):
    def put(self, tenant_id: str, owner_id: str, kind: str, data: bytes, *,
            content_type: str = "application/octet-stream", metadata: dict[str, Any] | None = None,
            retention_until: str | None = None) -> ObjectRecord: ...
    def get(self, key: str, tenant_id: str, owner_id: str) -> bytes: ...
    def delete(self, key: str, tenant_id: str, owner_id: str) -> bool: ...
    def signed_download(self, key: str, tenant_id: str, owner_id: str, expires_seconds: int = 300) -> str: ...
