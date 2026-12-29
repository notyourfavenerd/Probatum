"""Logging redaction utilities for secrets and bearer credentials."""
from __future__ import annotations
import logging
from probatum.security.secrets import redact_text

class SecretRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered)
        record.args = ()
        # Exception messages can carry provider responses, request fragments or
        # credential-bearing URLs. Format once, redact, and prevent the handler
        # from appending an unsanitized traceback afterward.
        if record.exc_info:
            try:
                record.exc_text = redact_text(logging.Formatter().formatException(record.exc_info))
            finally:
                record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True

def install_secret_redaction() -> None:
    root = logging.getLogger()
    if not any(isinstance(item, SecretRedactionFilter) for item in root.filters):
        root.addFilter(SecretRedactionFilter())
    for handler in root.handlers:
        if not any(isinstance(item, SecretRedactionFilter) for item in handler.filters):
            handler.addFilter(SecretRedactionFilter())
