from __future__ import annotations

import pytest
from pydantic import BaseModel

from probatum.kernel.budget import BudgetedModel, model_usage_context
from probatum.kernel.llm import ModelError
from probatum.kernel.store import StorageLimitExceeded, Store


class Reply(BaseModel):
    answer: str


class MeteredFake:
    identity = "fake/provider-model"
    supports_concurrent_requests = True
    def __init__(self, usage=None):
        self.calls = 0
        self.last_usage = usage
    def ask(self, system, user, schema):
        self.calls += 1
        return schema(answer="complete")


def _task(store):
    store.create("meter-task", "meter model requests", "meter-user")


def test_model_call_budget_is_reserved_before_provider_invocation(tmp_path):
    store = Store(str(tmp_path / "model-calls.db"))
    _task(store)
    store.set_usage_limit("tenant:meter-user", "meter-user", "model_calls", 1, 3600)
    fake = MeteredFake()
    model = BudgetedModel(store, fake)
    with model_usage_context("meter-task", "meter-user", "tenant:meter-user"):
        assert model.ask("system", "user", Reply).answer == "complete"
        with pytest.raises(StorageLimitExceeded, match="model_calls quota exceeded"):
            model.ask("system", "second call", Reply)
    assert fake.calls == 1
    usage = store.usage_snapshot("tenant:meter-user", "meter-user")
    assert next(row for row in usage["counters"] if row["resource"] == "model_calls")["count"] == 1


def test_provider_token_usage_is_counted_and_token_quota_fails_explicitly(tmp_path):
    store = Store(str(tmp_path / "model-tokens.db"))
    _task(store)
    store.set_usage_limit("tenant:meter-user", "meter-user", "model_tokens", 10, 3600)
    fake = MeteredFake({"prompt_tokens": 7, "completion_tokens": 6, "total_tokens": 13})
    model = BudgetedModel(store, fake)
    with model_usage_context("meter-task", "meter-user", "tenant:meter-user"):
        with pytest.raises(StorageLimitExceeded, match="model_tokens quota exceeded"):
            model.ask("system", "user", Reply)
    assert fake.calls == 1
    assert model.last_usage_meter["method"] == "PROVIDER_REPORTED"


def test_provider_usage_is_metered_even_when_model_call_fails(tmp_path):
    store = Store(str(tmp_path / "failed-model-usage.db"))
    _task(store)

    class FailedMeteredFake(MeteredFake):
        def __init__(self):
            super().__init__({"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15,
                              "cost_microunits": 27})
        def ask(self, system, user, schema):
            self.calls += 1
            raise ModelError("provider returned unusable structured output", retryable=True)

    fake = FailedMeteredFake()
    model = BudgetedModel(store, fake)
    with model_usage_context("meter-task", "meter-user", "tenant:meter-user"):
        with pytest.raises(ModelError, match="unusable structured output"):
            model.ask("system", "user", Reply)

    assert model.last_usage_meter["failed"] is True
    assert model.last_usage_meter["tokens"] == 15
    assert model.last_usage_meter["provider_cost_microunits"] == 27
    rows = store.usage_attribution("tenant:meter-user", "meter-user")
    assert any(row["resource"] == "model_tokens" and row["amount"] == 15 for row in rows)
    assert any(row["resource"] == "provider_cost" and row["amount"] == 27 for row in rows)
    assert any(row["resource"] == "input_tokens" and row["amount"] == 11 for row in rows)
    assert any(row["resource"] == "output_tokens" and row["amount"] == 4 for row in rows)


def test_missing_provider_token_usage_uses_explicit_bounded_estimate(tmp_path):
    store = Store(str(tmp_path / "model-estimates.db"))
    _task(store)
    fake = MeteredFake()
    model = BudgetedModel(store, fake)
    with model_usage_context("meter-task", "meter-user", "tenant:meter-user"):
        result = model.ask("system", "user", Reply)
    assert result.answer == "complete"
    assert model.last_usage_meter["method"] == "UTF8_BYTES_DIV_4_ESTIMATE"
    assert model.last_usage_meter["tokens"] > 0


def test_usage_budget_can_be_reduced_through_owner_scoped_api(tmp_path):
    from fastapi.testclient import TestClient
    from probatum.api import create_app
    from tests.test_context import Fake, TOKEN

    app = create_app(Fake(), str(tmp_path / "usage-api.db"), TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    response = client.put("/usage/limits", json={"resource": "model_calls", "limit": 5, "window_seconds": 3600})
    assert response.status_code == 200, response.text
    # Current API exposes separate owner and tenant snapshots.
    limits = client.get("/usage").json()["owner"]["limits"]
    item = next(limit for limit in limits if limit["resource"] == "model_calls")
    assert item["limit"] == 5 and item["window_seconds"] == 3600
    assert item["source"] == "USER_CONFIGURED_AND_PLATFORM_CEILING"
    too_broad = client.put("/usage/limits", json={"resource": "model_calls", "limit": 1_000_000})
    assert too_broad.status_code == 422
