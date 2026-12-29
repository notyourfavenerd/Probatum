from __future__ import annotations

import io
import json
from email.message import Message
from urllib.error import HTTPError

import pytest

from probatum.kernel.llm import HttpModel, ModelError
from probatum.kernel.provider_health import CircuitOpen, ProviderHealthRegistry


class Reply:
    @classmethod
    def model_json_schema(cls):
        return {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}

    @classmethod
    def model_validate(cls, value):
        if not isinstance(value, dict) or not isinstance(value.get("answer"), str):
            raise ValueError("schema mismatch")
        return value


def _ok_response(content="{\"answer\":\"ok\"}"):
    body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                       "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}).encode()
    response = io.BytesIO(body)
    response.headers = Message()
    return response


def _http_error(code: int, retry_after: str | None = None):
    headers = Message()
    if retry_after:
        headers["Retry-After"] = retry_after
    return HTTPError("https://provider.example/v1/chat/completions", code, "temporary", headers,
                     io.BytesIO(b'{"error":{"status":"UNAVAILABLE"}}'))



def test_http_model_uses_configured_auth_header_and_scheme(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["headers"] = {key.lower(): value for key, value in request.header_items()}
        captured["timeout"] = timeout
        return _ok_response()

    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", fake_urlopen)
    model = HttpModel(
        "https://provider.example/v1", "opaque-token", "model", attempts=1,
        auth_header="x-provider-key", auth_scheme="Token",
    )

    assert model.ask("system", "user", Reply)["answer"] == "ok"
    assert captured["headers"]["X-provider-key".lower()] == "Token opaque-token"
    assert captured["timeout"] == 60


def test_http_model_rejects_header_injection_in_auth_configuration():
    with pytest.raises(ValueError, match="header name"):
        HttpModel("https://provider.example/v1", "key", "model", auth_header="X-Key\r\nInjected")
    with pytest.raises(ValueError, match="authentication scheme"):
        HttpModel("https://provider.example/v1", "key", "model", auth_scheme="Bearer\r\nInjected")

def test_http_503_is_retried_with_retry_after_then_succeeds(monkeypatch):
    registry = ProviderHealthRegistry()
    monkeypatch.setattr("probatum.kernel.llm.provider_health", registry)
    delays = []
    monkeypatch.setattr("probatum.kernel.llm.random.uniform", lambda _a, _b: 1.0)
    responses = [_http_error(503, "2"), _ok_response()]

    def fake_urlopen(_request, timeout):
        assert timeout == 60
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", fake_urlopen)
    model = HttpModel("https://provider.example/v1", "key", "model", attempts=2,
                      sleep=delays.append, retry_base_seconds=0.8, retry_max_seconds=5)

    assert model.ask("system", "user", Reply)["answer"] == "ok"
    assert delays == [2.0]
    assert registry.snapshot()["provider.example/model"]["status"] == "HEALTHY"
    assert registry.snapshot()["provider.example/model"]["failures"] == 0


def test_http_503_exhaustion_records_one_failure_per_logical_call(monkeypatch):
    registry = ProviderHealthRegistry(threshold=2, cooldown_seconds=10)
    monkeypatch.setattr("probatum.kernel.llm.provider_health", registry)
    monkeypatch.setattr("probatum.kernel.llm.random.uniform", lambda _a, _b: 1.0)
    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", lambda *_a, **_kw: (_ for _ in ()).throw(_http_error(503)))
    model = HttpModel("https://provider.example/v1", "key", "model", attempts=3, sleep=lambda _delay: None)

    with pytest.raises(ModelError) as caught:
        model._post({})
    assert caught.value.status_code == 503
    assert caught.value.retryable is True
    assert registry.snapshot()["provider.example/model"]["failures"] == 1


def test_provider_health_uses_model_error_status_code_and_ignores_nonretryable_errors():
    registry = ProviderHealthRegistry(threshold=2, cooldown_seconds=10)
    registry.record_failure("provider.example", ModelError("HTTP 503", retryable=True, status_code=503))
    assert registry.snapshot()["provider.example"]["last_error_class"] == "PROVIDER_5XX"
    registry.record_failure("provider.example", ModelError("HTTP 401", retryable=False, status_code=401))
    assert registry.snapshot()["provider.example"]["failures"] == 1
    registry.record_failure("provider.example", ModelError("HTTP 429", retryable=True, status_code=429))
    assert registry.snapshot()["provider.example"]["status"] == "OPEN"


def test_provider_circuit_allows_only_one_half_open_probe(monkeypatch):
    now = {"value": 100.0}
    monkeypatch.setattr("probatum.kernel.provider_health.time.monotonic", lambda: now["value"])
    registry = ProviderHealthRegistry(threshold=1, cooldown_seconds=5)
    registry.record_failure("provider.example", ModelError("HTTP 503", retryable=True, status_code=503))
    with pytest.raises(CircuitOpen):
        registry.before_call("provider.example")

    now["value"] = 106.0
    registry.before_call("provider.example")
    assert registry.snapshot()["provider.example"]["status"] == "HALF_OPEN"
    with pytest.raises(CircuitOpen):
        registry.before_call("provider.example")

    registry.record_success("provider.example", 14)
    registry.before_call("provider.example")
    assert registry.snapshot()["provider.example"]["status"] == "HEALTHY"


def test_nonretryable_half_open_probe_releases_circuit(monkeypatch):
    now = {"value": 10.0}
    monkeypatch.setattr("probatum.kernel.provider_health.time.monotonic", lambda: now["value"])
    registry = ProviderHealthRegistry(threshold=1, cooldown_seconds=2)
    registry.record_failure("provider.example", ModelError("HTTP 503", retryable=True, status_code=503))
    now["value"] = 13.0
    registry.before_call("provider.example")
    registry.record_failure("provider.example", ModelError("HTTP 401", retryable=False, status_code=401))
    registry.before_call("provider.example")
    assert registry.snapshot()["provider.example"]["status"] == "HEALTHY"


def test_traced_model_records_usage_and_failed_fallback_metrics(monkeypatch):
    from probatum.observability.metrics import MetricsRegistry
    from probatum.workers.service import TracedModel

    registry = MetricsRegistry()
    monkeypatch.setattr("probatum.workers.service.metrics", registry)

    class FailedRoutedModel:
        identity = "fallback.example/fallback-model"
        primary_identity = "generativelanguage.googleapis.com/gemini"
        last_usage = {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15,
                      "cost_microunits": 8}
        last_route_metadata = {"fallback_used": True, "fallback_succeeded": False}

        def ask(self, system, user, schema):
            raise ModelError("both model providers failed", retryable=True)

    traced = TracedModel(FailedRoutedModel())
    with pytest.raises(ModelError, match="both model providers failed"):
        traced.ask("system", "user", Reply)

    rendered = registry.render_prometheus()
    assert 'probatum_usage_units_total{resource="model_calls",result="failure"} 1' in rendered
    assert 'probatum_usage_units_total{resource="model_tokens",result="failure"} 15' in rendered
    assert 'probatum_usage_units_total{resource="provider_cost",result="failure"} 8' in rendered
    assert 'probatum_events_total{event="provider_recovery",result="failure"} 1' in rendered


def test_http_429_is_not_retried_on_the_same_provider(monkeypatch):
    calls = []
    registry = ProviderHealthRegistry()
    monkeypatch.setattr("probatum.kernel.llm.provider_health", registry)

    def rate_limited(_request, timeout):
        calls.append(timeout)
        raise _http_error(429, "30")

    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", rate_limited)
    model = HttpModel("https://provider.example/v1", "key", "model", attempts=3,
                      sleep=lambda _delay: None)
    with pytest.raises(ModelError) as caught:
        model.ask("system", "user", Reply)
    assert caught.value.status_code == 429
    assert len(calls) == 1
