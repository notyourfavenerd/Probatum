"""Fail-closed secret loading and value redaction.

Secrets may be supplied directly through an environment variable, through the
conventional ``NAME_FILE`` Docker-secret path, or as an explicit ``env://`` /
``file://`` reference. Values are never included in exceptions or diagnostics.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path


class SecretConfigurationError(RuntimeError):
    pass


def _read_secret_file(path_text: str) -> str:
    path = Path(path_text)
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode):
            raise SecretConfigurationError("configured secret path is not a regular file")
        if info.st_size > 65536:
            raise SecretConfigurationError("configured secret file exceeds 64 KiB")
        value = resolved.read_text(encoding="utf-8")
    except SecretConfigurationError:
        raise
    except Exception:
        raise SecretConfigurationError("configured secret file could not be read") from None
    return value[:-1] if value.endswith("\n") else value


def resolve_secret_reference(value: str | None) -> str | None:
    if value is None:
        return None
    if value.startswith("env://"):
        name = value[6:]
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,127}", name):
            raise SecretConfigurationError("invalid environment secret reference")
        result = os.environ.get(name)
        if result is None:
            raise SecretConfigurationError(f"referenced secret is not configured: {name}")
        return result
    if value.startswith("file://"):
        path = value[7:]
        if not path.startswith("/"):
            raise SecretConfigurationError("secret file references must use an absolute path")
        return _read_secret_file(path)
    return value


def load_secret(name: str, *, required: bool = False, minimum_length: int = 0) -> str:
    """Read NAME or NAME_FILE; reject conflicting dual configuration."""
    direct = os.environ.get(name)
    file_path = os.environ.get(name + "_FILE")
    if direct and file_path:
        raise SecretConfigurationError(f"configure either {name} or {name}_FILE, not both")
    value = _read_secret_file(file_path) if file_path else resolve_secret_reference(direct)
    if value is None or value == "":
        if required:
            raise SecretConfigurationError(f"required secret {name} is not configured")
        return ""
    if len(value) < minimum_length:
        raise SecretConfigurationError(f"configured secret {name} is shorter than the minimum length")
    return value


_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(api[_-]?key|secret|password|token|access[_-]?token|refresh[_-]?token|client[_-]?secret)"
    r"([\"']?\s*[:=]\s*[\"']?)([^\s,;\"']+)"
)
_BEARER = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]{12,}")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----.*?"
    r"-----END (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----",
    re.DOTALL,
)
_TOKEN_PATTERNS = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                         # AWS access key ID
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),              # Slack token
    re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{12,}\b"),  # Stripe key
)


def redact_text(value: str) -> str:
    """Redact common credential forms while retaining surrounding provenance text."""
    value = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", value)
    value = _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", value)
    value = _BEARER.sub(r"\1[REDACTED]", value)
    for pattern in _TOKEN_PATTERNS:
        value = pattern.sub("[REDACTED TOKEN]", value)
    return value


def redact_mapping(value):
    """Recursively redact sensitive dictionary keys before external serialization."""
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            if re.search(r"(?i)(password|secret|api[_-]?key|token|credential|private[_-]?key|salt)", str(key)):
                output[key] = "[REDACTED]"
            else:
                output[key] = redact_mapping(item)
        return output
    if isinstance(value, (list, tuple)):
        return [redact_mapping(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value
