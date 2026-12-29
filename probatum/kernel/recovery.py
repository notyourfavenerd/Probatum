"""Deterministic failure classification and bounded recovery decisions."""
from __future__ import annotations

import re


def _safe_message(exc: BaseException, limit: int = 240) -> str:
    text = str(exc or "")
    text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", text)
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "[REDACTED_KEY]", text)
    text = re.sub(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED]", text)
    return text[:limit]


def classify_failure(exc: BaseException, attempt: int, max_attempts: int) -> dict:
    """Return a bounded, auditable recovery decision without retrying blindly."""
    name = type(exc).__name__
    message = str(exc or "")
    lower = message.lower()
    category, retryable, action, reason = "INTERNAL_ERROR", False, "FAIL_PERMANENT", "Unexpected execution error requires inspection."

    if name == "NodeHalt":
        category, action = "INPUT_OR_EVIDENCE_BLOCKED", "FAIL_PERMANENT"
        reason = "The capability stopped because required input or admissible evidence was unavailable."
    elif name == "ModelError":
        status = re.search(r"\bHTTP\s+(\d{3})\b", message, re.I)
        code = int(status.group(1)) if status else None
        if code == 429:
            category, retryable, action = "RATE_LIMITED", True, "RETRY_BOUNDED"
            reason = "Provider rate limit; retry only within the capability attempt budget."
        elif code is not None and code >= 500:
            category, retryable, action = "PROVIDER_UNAVAILABLE", True, "RETRY_BOUNDED"
            reason = "Provider returned a server error; retry only within the capability attempt budget."
        elif code in {401, 403}:
            category, action = "PROVIDER_AUTHORIZATION", "CONFIGURATION_REQUIRED"
            reason = "Provider credentials or permissions need correction; retrying unchanged credentials is not useful."
        elif code in {400, 404, 422}:
            category, action = "PROVIDER_REQUEST_REJECTED", "CONFIGURATION_REQUIRED"
            reason = "Provider rejected the request; inspect endpoint, model and request schema."
        elif "network error" in lower or "timed out" in lower or "timeout" in lower:
            category, retryable, action = "NETWORK_TRANSIENT", True, "RETRY_BOUNDED"
            reason = "A transient network condition may recover within the bounded attempt budget."
        elif "missing environment variable" in lower:
            category, action = "CONFIGURATION_MISSING", "CONFIGURATION_REQUIRED"
            reason = "Required provider configuration is missing."
        elif "schema" in lower or "unreadable response" in lower or "json" in lower:
            category, retryable, action = "INVALID_MODEL_RESPONSE", True, "RETRY_BOUNDED"
            reason = "The provider response was not usable; retry is bounded and repeated invalid responses escalate."
        else:
            category, retryable, action = "MODEL_PROVIDER_ERROR", True, "RETRY_BOUNDED"
            reason = "Unclassified model-provider failure; retry is permitted only within a strict attempt budget."
    elif name in {"TimeoutError", "ConnectionError", "OSError", "OperationalError"}:
        category, retryable, action = "TRANSIENT_INFRASTRUCTURE", True, "RETRY_BOUNDED"
        reason = "A transient infrastructure failure may recover within the bounded attempt budget."
    elif name in {"ValueError", "TypeError", "KeyError", "AttributeError"}:
        category, action = "CAPABILITY_CONTRACT_OR_IMPLEMENTATION_ERROR", "FAIL_PERMANENT"
        reason = "A contract or implementation defect must be corrected; automatic retries would repeat it."

    attempt = max(1, int(attempt))
    max_attempts = max(1, int(max_attempts))
    exhausted = attempt >= max_attempts
    if retryable and exhausted:
        action = "ESCALATE_RETRY_EXHAUSTED"
        reason = "The retryable failure exhausted the configured attempt budget; human or operator intervention is required."
    delay = min(60, 2 ** min(attempt, 6)) if retryable and not exhausted else 0
    return {
        "schema_version": "1.0",
        "category": category,
        "retryable": retryable,
        "action": action,
        "attempt": attempt,
        "max_attempts": max_attempts,
        "attempts_remaining": max(0, max_attempts - attempt),
        "delay_seconds": delay,
        "exhausted": exhausted,
        "reason": reason,
        "error_class": name,
        "safe_error_summary": _safe_message(exc),
    }
