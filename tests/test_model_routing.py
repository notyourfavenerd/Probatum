from __future__ import annotations

from pydantic import BaseModel
import pytest

from probatum.kernel.llm import HttpModel, ModelError, ModelRouter, model_from_env


class Reply(BaseModel):
    answer: str


class StubModel:
    supports_concurrent_requests = True

    def __init__(self, name: str, *, result: str = "ok", error: Exception | None = None, usage=None):
        self.identity = name
        self.result = result
        self.error = error
        self._explicit_usage = usage is not None
        self.last_usage = usage or {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        self.calls = 0

    def ask(self, system, user, schema):
        self.calls += 1
        if self.error:
            # By default, a rejected request has no provider-reported usage.
            # Tests that model a successful response followed by a later repair
            # failure pass usage explicitly and retain it.
            if not self._explicit_usage:
                self.last_usage = None
            raise self.error
        return schema(answer=self.result)


def test_router_uses_primary_without_touching_fallback():
    primary = StubModel("google/model-primary")
    fallback = StubModel("fallback.example/fallback-model")
    router = ModelRouter(primary, fallback, role="primary")

    result = router.ask("system", "user", Reply)

    assert result.answer == "ok"
    assert primary.calls == 1
    assert fallback.calls == 0
    assert router.identity == "google/model-primary"
    assert router.last_usage["total_tokens"] == 15
    assert router.last_route_metadata == {
        "role": "primary", "selected_model": "google/model-primary",
        "fallback_used": False, "attempts": 1,
    }


def test_router_fails_over_only_after_retryable_provider_error():
    primary = StubModel("google/model-primary", error=ModelError("quota", retryable=True, status_code=429))
    fallback = StubModel("fallback.example/fallback-model", result="fallback result")
    router = ModelRouter(primary, fallback, role="eval")

    result = router.ask("system", "user", Reply)

    assert result.answer == "fallback result"
    assert primary.calls == 1 and fallback.calls == 1
    assert router.identity == fallback.identity
    assert router.last_usage["total_tokens"] == 15
    route = router.last_route_metadata
    assert route["role"] == "eval"
    assert route["fallback_used"] is True
    assert route["attempts"] == 2
    assert route["fallback_succeeded"] is True
    assert route["primary_failure"] == "RETRYABLE_PROVIDER_FAILURE"


def test_router_does_not_hide_auth_or_schema_failures():
    for error in (
        ModelError("unauthorized", retryable=False, status_code=401),
        ModelError("schema mismatch", retryable=False),
    ):
        primary = StubModel("google/model-primary", error=error)
        fallback = StubModel("fallback.example/fallback-model")
        router = ModelRouter(primary, fallback)
        with pytest.raises(ModelError):
            router.ask("system", "user", Reply)
        assert fallback.calls == 0


def _set_primary_env(monkeypatch):
    monkeypatch.setenv("PRIMARY_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("PRIMARY_API_KEY", "primary-test-key")
    monkeypatch.setenv("PRIMARY_MODEL", "primary-model")
    monkeypatch.setenv("PROBATUM_ROUTING_ENABLED", "1")
    monkeypatch.delenv("EVAL_API_KEY", raising=False)
    monkeypatch.delenv("EVAL_API_KEY_FILE", raising=False)


def _clear_fallback_env(monkeypatch):
    for name in ("FALLBACK_BASE_URL", "FALLBACK_API_KEY", "FALLBACK_API_KEY_FILE", "FALLBACK_MODEL",
                 "FALLBACK_AUTH_HEADER", "FALLBACK_AUTH_SCHEME", "FALLBACK_RESPONSE_FORMAT",
                 "FALLBACK_OUTPUT_PARAMETER", "PRIMARY_FALLBACK_MODEL", "EVAL_FALLBACK_MODEL"):
        monkeypatch.delenv(name, raising=False)


def test_env_factory_uses_generic_fallback_configuration_for_multiple_providers(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("EVAL_MODEL", "evaluation-model")
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://api.mistral.ai/v1")
    monkeypatch.setenv("FALLBACK_API_KEY", "fallback-test-key")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-small-model")
    monkeypatch.setenv("FALLBACK_RESPONSE_FORMAT", "json_schema")
    monkeypatch.setenv("FALLBACK_OUTPUT_PARAMETER", "max_completion_tokens")
    monkeypatch.setenv("EVAL_FALLBACK_MODEL", "fallback-evaluation-model")

    primary = model_from_env("PRIMARY")
    evaluator = model_from_env("EVAL")

    assert isinstance(primary, ModelRouter)
    assert isinstance(evaluator, ModelRouter)
    assert primary.primary.identity.endswith("/primary-model")
    assert evaluator.primary.identity.endswith("/evaluation-model")
    assert primary.fallback.identity == "api.mistral.ai/fallback-small-model"
    assert evaluator.fallback.identity == "api.mistral.ai/fallback-evaluation-model"
    assert primary.fallback.url == "https://api.mistral.ai/v1/chat/completions"
    assert primary.primary.key == "primary-test-key"
    assert primary.fallback.key == evaluator.fallback.key == "fallback-test-key"
    assert primary.fallback.response_format_mode == "json_schema"
    assert primary.fallback.max_output_parameter == "max_completion_tokens"


def test_env_factory_supports_custom_compatible_endpoint_and_auth_header(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://inference.example/v1")
    monkeypatch.setenv("FALLBACK_API_KEY", "opaque-provider-token")
    monkeypatch.setenv("FALLBACK_MODEL", "provider-model")
    monkeypatch.setenv("FALLBACK_AUTH_HEADER", "x-api-key")
    monkeypatch.setenv("FALLBACK_AUTH_SCHEME", "")
    monkeypatch.setenv("FALLBACK_RESPONSE_FORMAT", "json_object")

    model = model_from_env("PRIMARY")

    assert isinstance(model, ModelRouter)
    assert model.fallback.auth_header == "x-api-key"
    assert model.fallback.auth_scheme == ""
    assert model.fallback.url == "https://inference.example/v1/chat/completions"


def test_env_factory_works_without_fallback_and_can_disable_routing(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("PROBATUM_ROUTING_ENABLED", "0")
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://api.mistral.ai/v1")
    monkeypatch.setenv("FALLBACK_API_KEY", "fallback-test-key")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-model")

    model = model_from_env("PRIMARY")

    assert isinstance(model, HttpModel)
    assert model.identity.endswith("/primary-model")


def test_partial_generic_fallback_configuration_fails_clearly(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://api.mistral.ai/v1")
    monkeypatch.delenv("FALLBACK_API_KEY", raising=False)
    monkeypatch.delenv("FALLBACK_API_KEY_FILE", raising=False)
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-model")

    with pytest.raises(ModelError, match="FALLBACK_API_KEY"):
        model_from_env("PRIMARY")


def test_env_factory_keeps_generic_fallback_optional(monkeypatch):
    _set_primary_env(monkeypatch)
    _clear_fallback_env(monkeypatch)

    model = model_from_env("PRIMARY")

    assert isinstance(model, HttpModel)
    assert model.identity.endswith("/primary-model")


def test_env_factory_preserves_explicit_separate_evaluator_provider(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("EVAL_BASE_URL", "https://evaluator.example/v1")
    monkeypatch.setenv("EVAL_API_KEY", "separate-evaluator-key")
    monkeypatch.setenv("EVAL_MODEL", "separate-review-model")
    monkeypatch.setenv("PROBATUM_ROUTING_ENABLED", "0")

    evaluator = model_from_env("EVAL")

    assert isinstance(evaluator, HttpModel)
    assert evaluator.identity == "evaluator.example/separate-review-model"
    assert evaluator.key == "separate-evaluator-key"


def test_durable_worker_uses_the_same_provider_neutral_fallback_configuration(monkeypatch, tmp_path):
    from probatum.workers.service import worker_from_env

    monkeypatch.setenv("PROBATUM_DB", str(tmp_path / "routed-worker.db"))
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("EVAL_MODEL", "evaluation-model")
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://inference.example/v1")
    monkeypatch.setenv("FALLBACK_API_KEY", "fallback-test-key")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-model")
    monkeypatch.setenv("PROBATUM_ENABLE_LLM_PLANNER", "0")

    worker = worker_from_env()
    producer_router = worker.producer.model.model
    evaluator_router = worker.evaluator.model.model

    assert isinstance(producer_router, ModelRouter)
    assert isinstance(evaluator_router, ModelRouter)
    assert producer_router.fallback.identity == evaluator_router.fallback.identity
    assert producer_router.fallback.url == "https://inference.example/v1/chat/completions"


def test_http_model_adds_a_hard_output_token_cap(monkeypatch):
    model = HttpModel("https://provider.example/v1", "key", "test-model", max_output_tokens=1234)
    captured = {}

    def fake_post(body):
        captured.update(body)
        return '{"answer":"bounded"}'

    monkeypatch.setattr(model, "_post", fake_post)
    assert model.ask("system", "user", Reply).answer == "bounded"
    assert captured["max_tokens"] == 1234


def test_router_usage_meter_records_actual_fallback_identity_and_route(tmp_path):
    from probatum.kernel.budget import BudgetedModel, model_usage_context
    from probatum.kernel.store import Store

    store = Store(str(tmp_path / "router-meter.db"))
    store.create("router-task", "route usage attribution", "router-owner")
    primary = StubModel("generativelanguage.googleapis.com/gemini-3.8-flash",
                        error=ModelError("quota", retryable=True, status_code=429))
    fallback = StubModel("fallback.example/fallback-model")
    model = BudgetedModel(store, ModelRouter(primary, fallback, role="primary"))

    with model_usage_context("router-task", "router-owner", "tenant:router-owner"):
        model.ask("system", "user", Reply)

    meter = model.last_usage_meter
    assert meter["model"].startswith("fallback.example/")
    assert meter["routing"]["fallback_used"] is True
    assert meter["routing"]["role"] == "primary"
    attributed = store.usage_attribution("tenant:router-owner", "router-owner")
    assert any(item["provider"] == "fallback.example" for item in attributed)


def test_env_factory_keeps_provider_neutral_fallback_optional(monkeypatch):
    monkeypatch.setenv("PRIMARY_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("PRIMARY_API_KEY", "gemini-test-key")
    monkeypatch.setenv("PRIMARY_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("PROBATUM_ROUTING_ENABLED", "1")
    _clear_fallback_env(monkeypatch)

    model = model_from_env("PRIMARY")

    assert isinstance(model, HttpModel)
    assert model.identity.endswith("/gemini-3.8-flash")


def test_env_factory_preserves_explicit_separate_evaluator_provider(monkeypatch):
    monkeypatch.setenv("PRIMARY_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/")
    monkeypatch.setenv("PRIMARY_API_KEY", "gemini-test-key")
    monkeypatch.setenv("PRIMARY_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("EVAL_BASE_URL", "https://evaluator.example/v1")
    monkeypatch.setenv("EVAL_API_KEY", "separate-evaluator-key")
    monkeypatch.setenv("EVAL_MODEL", "separate-review-model")
    monkeypatch.setenv("PROBATUM_ROUTING_ENABLED", "0")

    evaluator = model_from_env("EVAL")

    assert isinstance(evaluator, HttpModel)
    assert evaluator.identity == "evaluator.example/separate-review-model"
    assert evaluator.key == "separate-evaluator-key"


def test_durable_worker_uses_the_same_routed_provider_configuration(monkeypatch, tmp_path):
    from probatum.workers.service import worker_from_env

    monkeypatch.setenv("PROBATUM_DB", str(tmp_path / "routed-worker.db"))
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("EVAL_MODEL", "evaluation-model")
    monkeypatch.setenv("FALLBACK_BASE_URL", "https://inference.example/v1")
    monkeypatch.setenv("FALLBACK_API_KEY", "fallback-test-key")
    monkeypatch.setenv("FALLBACK_MODEL", "fallback-model")
    monkeypatch.setenv("PROBATUM_ENABLE_LLM_PLANNER", "0")

    worker = worker_from_env()
    producer_router = worker.producer.model.model
    evaluator_router = worker.evaluator.model.model

    assert isinstance(producer_router, ModelRouter)
    assert isinstance(evaluator_router, ModelRouter)
    assert producer_router.primary.identity.endswith("/primary-model")
    assert evaluator_router.primary.identity.endswith("/evaluation-model")
    assert producer_router.fallback.identity == evaluator_router.fallback.identity
    assert producer_router.fallback.url == "https://inference.example/v1/chat/completions"


def test_http_model_uses_provider_json_schema_format_and_repairs_once(monkeypatch):
    model = HttpModel("https://provider.example/v1", "key", "model", response_format_mode="json_schema")
    captured = []
    replies = ['Here is the result: not-json', '{"answer":"repaired"}']

    def fake_post(body):
        captured.append(body)
        return replies.pop(0)

    monkeypatch.setattr(model, "_post", fake_post)
    result = model.ask("system", "user", Reply)

    assert result.answer == "repaired"
    assert captured[0]["response_format"]["type"] == "json_schema"
    assert captured[0]["response_format"]["json_schema"]["schema"]["properties"]["answer"]["type"] == "string"
    assert len(captured[1]["messages"]) == 2
    assert captured[1]["messages"][0]["role"] == "system"
    assert captured[1]["messages"][1]["role"] == "user"
    assert "Validation issues" in captured[1]["messages"][-1]["content"]
    assert "PRIOR OUTPUT" in captured[1]["messages"][-1]["content"]
    assert all(message.get("content") != "user" for message in captured[1]["messages"])


def test_http_model_extracts_json_from_fence_and_provider_response_envelope(monkeypatch):
    model = HttpModel("https://provider.example/v1", "key", "model")
    monkeypatch.setattr(model, "_post", lambda _body: 'Result:\n```json\n{"response":{"answer":"ok"}}\n```')
    assert model.ask("system", "user", Reply).answer == "ok"


def test_malformed_output_is_retryable_after_one_repair(monkeypatch):
    model = HttpModel("https://provider.example/v1", "key", "model")
    monkeypatch.setattr(model, "_post", lambda _body: "not json at all")
    with pytest.raises(ModelError, match="after one repair attempt") as caught:
        model.ask("system", "user", Reply)
    assert caught.value.retryable is True


def test_http_model_retains_billable_usage_when_schema_repair_request_fails(monkeypatch):
    import io
    import json
    from email.message import Message
    from urllib.error import HTTPError

    model = HttpModel("https://provider.example/v1", "key", "model", attempts=1)
    ok_body = json.dumps({
        "choices": [{"finish_reason": "stop", "message": {"content": "not-json"}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }).encode()
    ok_response = io.BytesIO(ok_body)
    ok_response.headers = Message()
    failed_repair = HTTPError("https://provider.example/v1/chat/completions", 503, "busy", Message(), io.BytesIO(b"{}"))
    responses = [ok_response, failed_repair]

    def fake_urlopen(_request, timeout):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", fake_urlopen)
    with pytest.raises(ModelError) as caught:
        model.ask("system", "user", Reply)
    assert caught.value.status_code == 503
    assert model.last_usage == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}


def test_router_aggregates_usage_from_schema_repair_and_provider_fallback():
    class UsageFailure(StubModel):
        def __init__(self, name, usage):
            super().__init__(name, error=ModelError("repair request received HTTP 503", retryable=True, status_code=503), usage=usage)

    primary = UsageFailure("generativelanguage.googleapis.com/gemini", {
        "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})
    fallback = StubModel("fallback.example/fallback-model", usage={
        "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100})
    router = ModelRouter(primary, fallback)

    assert router.ask("system", "user", Reply).answer == "ok"
    assert router.last_usage["total_tokens"] == 210
    assert router.last_route_metadata["provider_usage"] == [
        {"model": "generativelanguage.googleapis.com/gemini", "usage": {
            "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}},
        {"model": "fallback.example/fallback-model", "usage": {
            "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100}},
    ]


def test_budgeted_router_meters_spend_when_primary_and_fallback_both_fail(tmp_path):
    from probatum.kernel.budget import BudgetedModel, model_usage_context
    from probatum.kernel.store import Store

    store = Store(str(tmp_path / "failed-route-usage-attribution.db"))
    store.create("failed-route-task", "meter failed model route", "owner-failed-route")
    primary = StubModel(
        "generativelanguage.googleapis.com/gemini",
        error=ModelError("HTTP 503 after an earlier response", retryable=True, status_code=503),
        usage={"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
    )
    fallback = StubModel(
        "fallback.example/fallback-model",
        error=ModelError("schema remained invalid", retryable=True),
        usage={"prompt_tokens": 25, "completion_tokens": 5, "total_tokens": 30},
    )
    model = BudgetedModel(store, ModelRouter(primary, fallback))

    with model_usage_context("failed-route-task", "owner-failed-route", "tenant:owner-failed-route"):
        with pytest.raises(ModelError, match="schema remained invalid"):
            model.ask("system", "user", Reply)

    assert model.last_usage_meter["failed"] is True
    assert model.last_usage_meter["tokens"] == 80
    assert model.last_usage_meter["routing"]["fallback_succeeded"] is False
    rows = store.usage_attribution("tenant:owner-failed-route", "owner-failed-route")
    token_rows = [row for row in rows if row["resource"] == "model_tokens"]
    assert {(row["provider"], row["amount"]) for row in token_rows} == {
        ("generativelanguage.googleapis.com", 50), ("fallback.example", 30)}


def test_budgeted_router_attributes_primary_and_fallback_tokens_separately(tmp_path):
    from probatum.kernel.budget import BudgetedModel, model_usage_context
    from probatum.kernel.store import Store

    store = Store(str(tmp_path / "router-multi-provider-attribution.db"))
    store.create("multi-provider-task", "test provider usage attribution", "owner-1")
    primary = StubModel("generativelanguage.googleapis.com/gemini", usage={
        "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})
    primary.error = ModelError("schema mismatch after bounded repair", retryable=True)
    fallback = StubModel("fallback.example/fallback-model", usage={
        "prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100})
    model = BudgetedModel(store, ModelRouter(primary, fallback))

    with model_usage_context("multi-provider-task", "owner-1", "tenant:owner-1"):
        model.ask("system", "user", Reply)

    assert model.last_usage_meter["tokens"] == 210
    rows = store.usage_attribution("tenant:owner-1", "owner-1")
    token_rows = [row for row in rows if row["resource"] == "model_tokens"]
    assert {(row["provider"], row["amount"]) for row in token_rows} == {
        ("generativelanguage.googleapis.com", 110), ("fallback.example", 100)}


def test_router_does_not_fail_over_after_429_to_same_provider_host():
    primary = StubModel("provider.example/model-a", error=ModelError("rate limit", retryable=True, status_code=429))
    fallback = StubModel("provider.example/model-b", result="should not be called")
    router = ModelRouter(primary, fallback, role="primary")
    with pytest.raises(ModelError, match="rate limit"):
        router.ask("system", "user", Reply)
    assert primary.calls == 1
    assert fallback.calls == 0


def test_env_factory_loads_opt_in_prompt_cache_configuration(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("PROBATUM_PROMPT_CACHE_MODE", "anthropic_explicit")
    monkeypatch.setenv("PROBATUM_PROMPT_CACHE_SESSION_FIELD", "session_id")
    monkeypatch.setenv("PROBATUM_PROMPT_CACHE_TTL", "1h")
    model = model_from_env("PRIMARY")
    assert isinstance(model, HttpModel)
    assert model.prompt_cache_mode == "anthropic_explicit"
    assert model.prompt_cache_session_field == "session_id"
    assert model.prompt_cache_ttl == "1h"


def test_env_factory_rejects_unknown_prompt_cache_mode(monkeypatch):
    _set_primary_env(monkeypatch)
    monkeypatch.setenv("PROBATUM_PROMPT_CACHE_MODE", "magic-cache")
    with pytest.raises(ValueError, match="unsupported prompt cache mode"):
        model_from_env("PRIMARY")
