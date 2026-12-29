"""Per-execution task budgets; exhaustion is explicit and never silently successful."""
from __future__ import annotations
import contextvars, os, time, threading
from dataclasses import dataclass, field

class TaskBudgetExceeded(RuntimeError):
    def __init__(self, resource: str, limit: int | float, used: int | float):
        self.resource, self.limit, self.used = resource, limit, used
        super().__init__(f"task budget exhausted: {resource} ({used}>{limit})")

@dataclass
class TaskBudget:
    task_id: str
    limits: dict[str, int | float]
    store: object | None = None
    started: float = field(default_factory=time.monotonic)
    _elapsed_recorded: bool = False
    used: dict[str, int | float] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    def consume(self, resource: str, amount: int | float = 1) -> None:
        if amount < 0: raise ValueError("budget increments must be non-negative")
        with self._lock:
            used = self.used.get(resource, 0) + amount
            limit = self.limits.get(resource)
            if limit is not None and used > limit: raise TaskBudgetExceeded(resource, limit, used)
            if self.store is not None and limit is not None:
                try: used = self.store.consume_task_budget(self.task_id, resource, amount, limit)
                except Exception as exc:
                    if "task budget exhausted" in str(exc):
                        persisted = self.store.task_budget_usage(self.task_id, resource)
                        raise TaskBudgetExceeded(resource, limit, persisted) from None
                    raise
            self.used[resource] = used
    def apply_forecast(self, forecast: dict) -> None:
        """Apply a forecast-derived ceiling without weakening configured hard limits.

        Existing persisted spend is never reset. Forecast ceilings are always
        clamped to configured hard limits; if prior spend already exceeds a
        newly tightened ceiling, the next request is refused.
        """
        runtime = forecast.get("runtime_limits", {}) if isinstance(forecast, dict) else {}
        with self._lock:
            for resource in ("model_calls", "model_tokens"):
                requested = runtime.get(resource)
                if not isinstance(requested, (int, float)) or requested < 0:
                    continue
                configured = self.limits.get(resource)
                ceiling = min(configured, requested) if configured is not None else requested
                self.limits[resource] = ceiling

    def require_capacity(self, resource: str, amount: int | float) -> None:
        """Check projected capacity before starting a provider request."""
        if amount < 0:
            raise ValueError("projected budget increments must be non-negative")
        with self._lock:
            limit = self.limits.get(resource)
            used = self._spent(resource)
            if limit is not None and used + amount > limit:
                raise TaskBudgetExceeded(resource, limit, used + amount)

    def _spent(self, resource: str) -> int | float:
        persisted = self.store.task_budget_usage(self.task_id, resource) if self.store is not None else 0
        return max(persisted, self.used.get(resource, 0))
    def require(self, resource: str) -> None:
        """Refuse new spending once the limit has been reached."""
        limit = self.limits.get(resource)
        with self._lock:
            if limit is not None and (used := self._spent(resource)) >= limit:
                raise TaskBudgetExceeded(resource, limit, used)
    def record_spent(self, resource: str, amount: int | float) -> None:
        """Record usage that already happened, even when it overruns the limit."""
        limit = self.limits.get(resource)
        if limit is None:
            return
        with self._lock:
            used = self.used.get(resource, 0) + amount
            self.used[resource] = used
            if self.store is not None:
                try: self.store.consume_task_budget(self.task_id, resource, amount, limit, already_spent=True)
                except Exception as exc:
                    if "task budget exhausted" not in str(exc): raise
                    raise TaskBudgetExceeded(resource, limit, self._spent(resource)) from None
            if used > limit: raise TaskBudgetExceeded(resource, limit, used)
    def observe_max(self, resource: str, value: int | float) -> None:
        with self._lock:
            limit = self.limits.get(resource)
            if limit is not None and value > limit: raise TaskBudgetExceeded(resource, limit, value)
            if self.store is not None and limit is not None:
                try: value = self.store.observe_task_budget_max(self.task_id, resource, value, limit)
                except Exception as exc:
                    if "task budget exhausted" in str(exc): raise TaskBudgetExceeded(resource, limit, value) from None
                    raise
            self.used[resource] = max(self.used.get(resource, 0), value)
    def check_elapsed(self) -> None:
        if not self._elapsed_recorded:
            self.consume("execution_seconds", max(0.0, time.monotonic()-self.started))
            self._elapsed_recorded = True

_CURRENT: contextvars.ContextVar[TaskBudget | None] = contextvars.ContextVar("probatum_task_budget", default=None)
_NODE: contextvars.ContextVar[str | None] = contextvars.ContextVar("probatum_task_budget_node", default=None)

def configured_limits() -> dict[str, int | float]:
    return {"model_tokens": int(os.getenv("PROBATUM_TASK_MAX_MODEL_TOKENS", "500000")),
            "model_calls": int(os.getenv("PROBATUM_TASK_MAX_MODEL_CALLS", "250")),
            "provider_cost": int(os.getenv("PROBATUM_TASK_MAX_PROVIDER_COST_MICROUNITS", "100000000")),
            "tool_cost": int(os.getenv("PROBATUM_TASK_MAX_TOOL_COST_UNITS", "10000")),
            "execution_seconds": float(os.getenv("PROBATUM_TASK_MAX_EXECUTION_SECONDS", "3600")),
            "node_count": int(os.getenv("PROBATUM_TASK_MAX_NODES", "500")),
            "parallelism": int(os.getenv("PROBATUM_TASK_MAX_PARALLELISM", "1")),
            "storage_bytes": int(os.getenv("PROBATUM_TASK_MAX_STORAGE_BYTES", str(512*1024*1024))),
            "retrieval_units": int(os.getenv("PROBATUM_TASK_MAX_RETRIEVAL_UNITS", "1000"))}

def current_budget() -> TaskBudget | None: return _CURRENT.get()
def current_node_id() -> str | None: return _NODE.get()

class budget_node_context:
    def __init__(self, node_id: str): self.node_id=node_id; self.token=None
    def __enter__(self): self.token=_NODE.set(str(self.node_id)[:128]); return self.node_id
    def __exit__(self, *_): _NODE.reset(self.token)

class task_budget_context:
    def __init__(self, task_id: str, limits: dict | None = None, store=None): self.budget = TaskBudget(task_id, limits or configured_limits(), store=store); self.token = None
    def __enter__(self): self.token = _CURRENT.set(self.budget); return self.budget
    def __exit__(self, exc_type, exc, tb):
        try:
            self.budget.check_elapsed()
        except TaskBudgetExceeded:
            if exc_type is None: raise
        finally:
            _CURRENT.reset(self.token)
