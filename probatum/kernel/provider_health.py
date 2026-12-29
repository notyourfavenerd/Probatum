"""Provider health, retry classification and half-open circuit-breaker primitives."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class ProviderState:
    failures: int = 0
    successes: int = 0
    opened_until: float = 0.0
    probe_in_flight: bool = False
    probe_token: int = 0
    last_error_class: str | None = None
    latency_ms: float | None = None


class CircuitOpen(RuntimeError):
    pass


class ProviderHealthRegistry:
    def __init__(self, threshold: int = 5, cooldown_seconds: float = 30):
        self.threshold = max(1, int(threshold))
        self.cooldown = max(1.0, float(cooldown_seconds))
        self._lock = threading.RLock()
        self._states: dict[str, ProviderState] = {}

    @staticmethod
    def classify(exc: BaseException) -> str:
        # ModelError exposes status_code; urllib/http exceptions may expose code.
        code = getattr(exc, "status_code", None)
        if not isinstance(code, int):
            code = getattr(exc, "code", None)
        if code == 429:
            return "RATE_LIMIT"
        if code in {408, 425}:
            return "PROVIDER_TRANSIENT_HTTP"
        if isinstance(code, int) and code >= 500:
            return "PROVIDER_5XX"
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return "NETWORK"
        if getattr(exc, "retryable", False):
            return "RETRYABLE_PROVIDER_ERROR"
        return "NON_RETRYABLE"

    def before_call(self, provider: str) -> int | None:
        """Return a token when this call is the half-open probe, otherwise None."""
        now = time.monotonic()
        with self._lock:
            state = self._states.setdefault(provider, ProviderState())
            if state.opened_until > now:
                raise CircuitOpen("provider circuit is open")
            # After cooldown, permit exactly one half-open probe. Concurrent calls
            # are held off until that probe demonstrates provider recovery.
            if state.failures >= self.threshold:
                if state.probe_in_flight:
                    raise CircuitOpen("provider circuit is half-open; recovery probe is in flight")
                state.probe_in_flight = True
                state.probe_token += 1
                return state.probe_token
        return None

    def release_probe(self, provider: str, token: int) -> None:
        """Free a probe that ended without recording a result."""
        with self._lock:
            state = self._states.get(provider)
            if state and state.probe_in_flight and state.probe_token == token:
                state.probe_in_flight = False

    def record_success(self, provider: str, latency_ms: float) -> None:
        with self._lock:
            state = self._states.setdefault(provider, ProviderState())
            state.successes += 1
            state.failures = 0
            state.opened_until = 0.0
            state.probe_in_flight = False
            state.last_error_class = None
            state.latency_ms = max(0.0, float(latency_ms))

    def record_failure(self, provider: str, exc: BaseException) -> None:
        category = self.classify(exc)
        now = time.monotonic()
        with self._lock:
            state = self._states.setdefault(provider, ProviderState())
            state.last_error_class = category
            if category == "NON_RETRYABLE":
                # A rejected credential or request is not an availability outage.
                # If it was the half-open probe, release the probe and close the
                # old outage window: the endpoint answered, albeit with an error.
                if state.probe_in_flight:
                    state.failures = 0
                    state.opened_until = 0.0
                    state.probe_in_flight = False
                return
            if state.probe_in_flight:
                # A failed half-open probe reopens the circuit for a fresh cooldown.
                state.failures = max(state.failures, self.threshold)
                state.opened_until = now + self.cooldown
                state.probe_in_flight = False
                return
            state.failures += 1
            if state.failures >= self.threshold:
                state.opened_until = now + self.cooldown

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            result = {}
            for provider, state in self._states.items():
                if state.opened_until > now:
                    status = "OPEN"
                elif state.probe_in_flight or state.failures >= self.threshold:
                    status = "HALF_OPEN"
                elif state.failures:
                    status = "DEGRADED"
                else:
                    status = "HEALTHY"
                result[provider] = {
                    "status": status,
                    "failures": state.failures,
                    "successes": state.successes,
                    "last_error_class": state.last_error_class,
                    "latency_ms": state.latency_ms,
                }
            return result


provider_health = ProviderHealthRegistry()
