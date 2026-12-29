"""Typed repository and unit-of-work contracts for Probatum persistence.

The protocols describe domain operations rather than SQL details.  SQLite's
Store implements these protocols today; later adapters can implement the same
contracts without changing orchestration or capability code.
"""
from __future__ import annotations

from contextlib import AbstractContextManager
from typing import Any, Protocol, runtime_checkable

from probatum.contracts.domain import (
    ArtifactRecord, MemoryRecord, SkillManifest, SourceRecord,
    TaskAggregateUpdate, TaskEvent, TaskRecord,
)


@runtime_checkable
class Transaction(Protocol):
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


@runtime_checkable
class TaskRepository(Protocol):
    def get_task(self, task_id: str, owner_id: str | None = None) -> TaskRecord: ...
    def update_task(self, update: TaskAggregateUpdate) -> TaskRecord: ...
    def create(self, task_id: str, original: str, owner_id: str = "local-user") -> None: ...


@runtime_checkable
class SourceRepository(Protocol):
    def add_source(self, task_id: str, kind: str, ref: str, sha: str, text: str,
                   trust: str, status: str, flags: list[str], metadata: dict | None = None) -> bool: ...
    def source_records(self, task_id: str, with_text: bool = False) -> list[SourceRecord]: ...


@runtime_checkable
class ArtifactRepository(Protocol):
    def add_artifact(self, task_id: str, node_id: str, kind: str, content: str, **lineage: Any) -> int: ...
    def artifact_records(self, task_id: str, latest_only: bool = True) -> list[ArtifactRecord]: ...


@runtime_checkable
class EventRepository(Protocol):
    def append_event(self, task_id: str, event_type: str, actor_type: str,
                     actor_id: str, payload: dict) -> dict: ...
    def verify_event_chain(self, task_id: str) -> dict: ...


@runtime_checkable
class MemoryRepository(Protocol):
    def get_memory_record(self, memory_id: str, owner_id: str) -> MemoryRecord: ...


@runtime_checkable
class SkillRepository(Protocol):
    def get_skill_manifest(self, skill_id: str, owner_id: str | None = None) -> SkillManifest: ...


@runtime_checkable
class UnitOfWork(Protocol):
    """Explicit transaction boundary for adapters that expose multi-repo work."""
    def transaction(self) -> AbstractContextManager[Transaction]: ...


@runtime_checkable
class ProbatumRepository( TaskRepository, SourceRepository, ArtifactRepository,
                     EventRepository, MemoryRepository, SkillRepository, Protocol):
    """Aggregate repository expected by the application services."""
