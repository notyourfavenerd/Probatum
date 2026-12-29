"""JSON log formatter. Secret redaction remains enforced by security filters."""
from __future__ import annotations
import json
import logging
from datetime import datetime, timezone
from probatum.observability.context import current_context


class JsonLogFormatter(logging.Formatter):
    """Emit bounded structured fields without serializing arbitrary record data."""
    def format(self, record: logging.LogRecord) -> str:
        context = current_context()
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name[:128],
            "message": record.getMessage()[:2000],
        }
        if context:
            payload.update(context.safe_dict())
        # Exception text is included only after installed secret-redaction filters.
        if record.exc_text:
            payload["exception"] = str(record.exc_text)[:4000]
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
