"""Low-cardinality, process-local operational metrics.

The registry deliberately accepts only bounded enumerated dimensions. It never
stores request paths, user content, identifiers, credentials, or model output.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from typing import Iterator

_ALLOWED = {
    "http_requests_total": {"method": {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "OTHER"},
                            "status_class": {"2xx", "3xx", "4xx", "5xx"}, "route": {"other"}},
    "probatum_usage_units_total": {"resource": {"model_tokens", "model_calls", "provider_cost", "tool_cost", "storage_bytes", "retrieval_units", "job_enqueues"}, "result": {"success", "failure", "limited"}},
    "probatum_events_total": {"event": {"task_outcome", "gate_failure", "retry", "provider_failure", "tool_failure",
                                     "budget_exhausted", "recovery_success", "storage_failure", "backup_failure", "security_event", "queue_backlog", "worker_failure", "provider_recovery"},
                         "result": {"success", "failure", "unknown", "limited"}},
}


def _labels(name: str, labels: dict[str, str]) -> tuple[tuple[str, str], ...]:
    allowed = _ALLOWED.get(name)
    if allowed is None or set(labels) != set(allowed):
        raise ValueError("unsupported metric or label set")
    result = []
    for key, value in labels.items():
        if value not in allowed[key]:
            raise ValueError(f"unsupported value for metric label: {key}")
        result.append((key, value))
    return tuple(sorted(result))


_DURATION_LABELS = {
    "http_request_duration_seconds": {"method": {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "OTHER"}, "route": {"other"}},
    "probatum_span_duration_seconds": {"stage": {"api.request", "task.execute", "intent.process", "context.retrieve", "model.call", "capability.execute", "tool.call", "artifact.persist", "assurance.check", "repair.execute", "worker.operation", "other"}},
    "probatum_queue_wait_seconds": {},
}

class MetricsRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._counters: dict[tuple[str, tuple], int] = defaultdict(int)
        self._durations: dict[tuple[str, tuple], list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])

    def increment(self, name: str, amount: int = 1, **labels: str) -> None:
        if not isinstance(amount, int) or amount < 0 or amount > 1_000_000:
            raise ValueError("metric increment must be a bounded non-negative integer")
        key = (name, _labels(name, labels))
        with self._lock:
            self._counters[key] += amount

    def observe(self, name: str, seconds: float, **labels: str) -> None:
        allowed = _DURATION_LABELS.get(name)
        if allowed is None or set(labels) != set(allowed):
            raise ValueError("unsupported observation")
        if any(value not in allowed[key] for key, value in labels.items()):
            raise ValueError("unsupported observation labels")
        if not isinstance(seconds, (int, float)) or seconds < 0 or seconds > 86_400:
            raise ValueError("duration out of bounds")
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            row = self._durations[key]
            row[0] += 1
            row[1] += float(seconds)
            row[2] = max(row[2], float(seconds))

    @contextmanager
    def time(self, name: str, **labels: str) -> Iterator[None]:
        start = time.monotonic()
        try:
            yield
        finally:
            self.observe(name, time.monotonic() - start, **labels)

    def render_prometheus(self) -> str:
        with self._lock:
            counters = list(self._counters.items())
            durations = list(self._durations.items())
        lines = ["# HELP probatum_events_total Bounded Probatum operational events.",
                 "# TYPE probatum_events_total counter", "# HELP http_requests_total HTTP requests by route class.",
                 "# TYPE http_requests_total counter"]
        for (name, labels), value in sorted(counters):
            label_text = ",".join(f'{k}="{v}"' for k, v in labels)
            lines.append(f"{name}{{{label_text}}} {value}")
        for metric_name in ("http_request_duration_seconds", "probatum_span_duration_seconds", "probatum_queue_wait_seconds"):
            lines.extend((f"# HELP {metric_name} Probatum bounded operational duration summary.", f"# TYPE {metric_name} summary"))
        for (name, labels), (count, total, maximum) in sorted(durations):
            label_text = ",".join(f'{k}="{v}"' for k, v in labels)
            suffix = f"{{{label_text}}}" if labels else ""
            lines.extend((f"{name}_count{suffix} {int(count)}",
                          f"{name}_sum{suffix} {total:.9f}",
                          f"{name}_max{suffix} {maximum:.9f}"))
        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
