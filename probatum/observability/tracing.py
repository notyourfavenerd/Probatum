"""Context-propagated, content-free task tracing for Probatum."""
from __future__ import annotations
import contextvars, logging, time, uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator
from probatum.observability.context import current_context, new_context, use_context

log = logging.getLogger("probatum.trace")
_SPAN_STACK: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("probatum_span_stack", default=())

@dataclass(frozen=True)
class Span:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str

@contextmanager
def span(name: str, **dimensions: str) -> Iterator[Span]:
    """Emit bounded start/end records; never accepts or records payload content."""
    parent = current_context()
    trace_id = parent.trace_id if parent else uuid.uuid4().hex
    stack = _SPAN_STACK.get()
    parent_id = stack[-1] if stack else (parent.span_id if parent else None)
    span_id = uuid.uuid4().hex[:16]
    safe_name = name if name in {"api.request", "task.execute", "intent.process", "context.retrieve", "model.call", "capability.execute", "tool.call", "artifact.persist", "assurance.check", "repair.execute", "worker.operation"} else "operation"
    safe_dims = {k: str(v)[:128] for k, v in dimensions.items() if k in {"task_id", "tenant_id", "node_id", "capability_id", "provider", "job_id"} and v}
    ctx = new_context(correlation_id=parent.correlation_id if parent else None, trace_id=trace_id,
                      span_id=span_id, **{k: v for k, v in safe_dims.items() if k in {"task_id", "tenant_id", "node_id", "capability_id", "job_id"}})
    record = Span(trace_id, span_id, parent_id, safe_name)
    token = _SPAN_STACK.set((*stack, span_id)); started = time.monotonic()
    try:
        with use_context(ctx):
            log.info("span_started", extra={"probatum_span": {"name": safe_name, "trace_id": trace_id, "span_id": span_id, "parent_span_id": parent_id, **safe_dims}})
            yield record
    except BaseException as exc:
        with use_context(ctx):
            from probatum.observability.metrics import metrics
            elapsed = time.monotonic()-started
            metrics.observe("probatum_span_duration_seconds", elapsed, stage=safe_name)
            log.warning("span_failed", extra={"probatum_span": {"name": safe_name, "trace_id": trace_id, "span_id": span_id, "duration_ms": round(elapsed*1000, 3), "error_type": type(exc).__name__, **safe_dims}})
        raise
    else:
        with use_context(ctx):
            from probatum.observability.metrics import metrics
            elapsed = time.monotonic()-started
            metrics.observe("probatum_span_duration_seconds", elapsed, stage=safe_name)
            log.info("span_completed", extra={"probatum_span": {"name": safe_name, "trace_id": trace_id, "span_id": span_id, "duration_ms": round(elapsed*1000, 3), **safe_dims}})
    finally:
        _SPAN_STACK.reset(token)
