import json
import logging

from probatum.observability.context import new_context, current_context, use_context
from probatum.observability.logging import JsonLogFormatter


def test_context_rejects_malformed_trace_identifiers():
    context = new_context(correlation_id="bad value", trace_id="xyz", span_id="short")
    assert context.correlation_id != "bad value"
    assert len(context.trace_id) == 32
    assert len(context.span_id) == 16


def test_context_only_accepts_known_bounded_dimensions():
    context = new_context(task_id="task-1", tenant_id="tenant-1", prompt="private text")
    data = context.safe_dict()
    assert data["task_id"] == "task-1"
    assert "prompt" not in data


def test_context_is_scoped_and_restored():
    context = new_context(correlation_id="corr-1")
    assert current_context() is None
    with use_context(context):
        assert current_context() == context
    assert current_context() is None


def test_json_formatter_emits_context_without_arbitrary_record_attributes():
    context = new_context(correlation_id="corr-2", task_id="task-2")
    record = logging.LogRecord("probatum.test", logging.INFO, __file__, 1, "safe message", (), None)
    record.private_payload = "must not leak"
    with use_context(context):
        result = json.loads(JsonLogFormatter().format(record))
    assert result["correlation_id"] == "corr-2"
    assert result["task_id"] == "task-2"
    assert "private_payload" not in result
