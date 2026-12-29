"""Context-local correlation and trace identifiers.

Only opaque identifiers and operational dimensions belong here. Never bind
prompts, source text, credentials, arbitrary URLs, or hidden model reasoning.
"""
from __future__ import annotations

import contextvars
import re
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from typing import Iterator

_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _valid(value: str | None, pattern: re.Pattern[str]) -> str | None:
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if pattern.fullmatch(value) else None


@dataclass(frozen=True)
class ObservabilityContext:
    correlation_id: str
    trace_id: str
    span_id: str
    task_id: str | None = None
    tenant_id: str | None = None
    node_id: str | None = None
    capability_id: str | None = None
    capability_version: str | None = None
    job_id: str | None = None
    provider: str | None = None
    tool_id: str | None = None

    def safe_dict(self) -> dict[str, str]:
        return {key: value for key, value in asdict(self).items() if value is not None}


_CURRENT: contextvars.ContextVar[ObservabilityContext | None] = contextvars.ContextVar(
    "probatum_observability_context", default=None
)


def new_context(correlation_id: str | None = None, trace_id: str | None = None,
                span_id: str | None = None, **dimensions: str | None) -> ObservabilityContext:
    return ObservabilityContext(
        correlation_id=_valid(correlation_id, _SAFE_ID) or str(uuid.uuid4()),
        trace_id=_valid(trace_id, _HEX32) or uuid.uuid4().hex,
        span_id=_valid(span_id, _HEX16) or uuid.uuid4().hex[:16],
        **{key: value for key, value in dimensions.items()
           if key in {"task_id", "tenant_id", "node_id", "capability_id", "capability_version", "job_id", "provider", "tool_id"}
           and isinstance(value, str) and value and len(value) <= 128},
    )


def current_context() -> ObservabilityContext | None:
    return _CURRENT.get()


def bind_context(context: ObservabilityContext):
    return _CURRENT.set(context)


def clear_context(token) -> None:
    _CURRENT.reset(token)


@contextmanager
def use_context(context: ObservabilityContext) -> Iterator[ObservabilityContext]:
    token = bind_context(context)
    try:
        yield context
    finally:
        clear_context(token)
