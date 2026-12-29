from __future__ import annotations

import pytest
from pydantic import BaseModel

from probatum.kernel.model_budget import estimate_model_budget
from probatum.kernel.task_budget import TaskBudget, TaskBudgetExceeded, task_budget_context
from probatum.kernel.budget import BudgetedModel, model_usage_context
from probatum.kernel.store import Store


class Reply(BaseModel):
    answer: str


class FakeModel:
    identity = "fake/model"
    supports_concurrent_requests = False

    def __init__(self):
        self.calls = 0
        self.last_usage = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}

    def ask(self, system, user, schema):
        self.calls += 1
        return schema(answer="done")


def test_forecast_is_deterministic_and_keeps_required_model_nodes():
    spec = {"execution_brief": "Compare the supplied reports and summarize the evidence.",
            "criteria": [{"id": "c1", "text": "Compare reported growth rates."}]}
    plan = {"task_family": "research_report", "assurance_profile": "STANDARD",
            "nodes": [
                {"id": "research", "capability_id": "research_worker", "required": True},
                {"id": "write", "capability_id": "report_writer", "required": True},
                {"id": "quotes", "capability_id": "quote_validator", "required": True},
            ]}
    sources = [{"source_id": 1, "chars": 20_000, "extraction_status": "READY"}]

    capabilities = {"research_worker": True, "report_writer": True, "quote_validator": False}
    first = estimate_model_budget(spec, plan, sources, options={"independent_evaluator": True},
                                  model_capabilities=capabilities)
    second = estimate_model_budget(spec, plan, sources, options={"independent_evaluator": True},
                                   model_capabilities=capabilities)

    assert first == second
    assert first["expected_remaining_model_calls"] >= 4  # two DAG models plus assurance calls
    assert first["expected_remaining_input_tokens"] > 0
    assert first["expected_remaining_output_tokens"] > 0
    assert first["runtime_limits"]["model_calls"] >= first["expected_model_calls"]
    assert first["quality_note"].find("Required execution nodes") >= 0
    assert "quote_validator" not in [stage["name"] for stage in first["stages"]]


def test_family_forecasts_reserve_only_family_review_and_transform_source_budget():
    transform = estimate_model_budget(
        {"execution_brief": "Rewrite while preserving the full meaning."},
        {"task_family": "content_transformation", "assurance_profile": "STANDARD",
         "nodes": [{"id": "transform", "capability_id": "content_transformation_worker", "required": True}]},
        [{"source_id": 1, "chars": 700_000, "extraction_status": "READY"}],
        options={"independent_evaluator": True})
    data = estimate_model_budget(
        {"execution_brief": "Summarize this dataset."},
        {"task_family": "structured_data_analysis", "assurance_profile": "STANDARD",
         "nodes": [{"id": "profile", "capability_id": "structured_data_profiler", "required": True}]},
        [{"source_id": 1, "chars": 100_000, "extraction_status": "READY"}],
        options={"independent_evaluator": False},
        model_capabilities={"structured_data_profiler": False})

    assert transform["source_chars_considered"] == 500_000
    assert transform["expected_remaining_model_calls"] >= 2  # transform + family review
    assert data["expected_remaining_model_calls"] == 1  # deterministic profile; model-based review only
    assert transform["expected_remaining_input_tokens"] > data["expected_remaining_input_tokens"]


def test_task_budget_forecast_can_tighten_but_not_lower_ceiling_below_spend():
    budget = TaskBudget("forecast", {"model_calls": 20, "model_tokens": 20_000})
    budget.consume("model_calls", 3)
    budget.consume("model_tokens", 2_000)
    budget.apply_forecast({"runtime_limits": {"model_calls": 8, "model_tokens": 6_000}})

    assert budget.limits["model_calls"] == 8
    assert budget.limits["model_tokens"] == 6_000
    budget.require_capacity("model_tokens", 3_000)
    with pytest.raises(TaskBudgetExceeded):
        budget.require_capacity("model_tokens", 5_000)

    budget.apply_forecast({"runtime_limits": {"model_calls": 1, "model_tokens": 100}})
    assert budget.limits["model_calls"] == 1
    assert budget.limits["model_tokens"] == 100
    with pytest.raises(TaskBudgetExceeded):
        budget.require_capacity("model_calls", 1)


def test_intent_and_context_model_calls_are_counted_in_the_task_budget(tmp_path):
    store = Store(str(tmp_path / "preflight-budget.db"))
    store.create("preflight-task", "prepare a summary", "preflight-user")
    fake = FakeModel()
    model = BudgetedModel(store, fake)
    with model_usage_context("preflight-task", "preflight-user", "tenant:preflight-user"):
        model.ask("system", "user", Reply)

    assert store.task_budget_usage("preflight-task", "model_calls") == 1
    assert store.task_budget_usage("preflight-task", "model_tokens") == 20
    summary = store.task_usage_summary("tenant:preflight-user", "preflight-user", "preflight-task")
    assert summary["model_calls"] == 1
    assert summary["input_tokens"] == 12
    assert summary["output_tokens"] == 8


def test_prompt_that_cannot_fit_is_blocked_before_provider_call(tmp_path):
    store = Store(str(tmp_path / "prompt-capacity.db"))
    store.create("capacity-task", "short task", "capacity-user")
    fake = FakeModel()
    model = BudgetedModel(store, fake)
    with task_budget_context("capacity-task", {"model_tokens": 1, "model_calls": 5}, store=store):
        with model_usage_context("capacity-task", "capacity-user", "tenant:capacity-user"):
            with pytest.raises(TaskBudgetExceeded, match="model_tokens"):
                model.ask("A sufficiently long system instruction", "A sufficiently long user request", Reply)

    assert fake.calls == 0
    assert store.task_budget_usage("capacity-task", "model_calls") == 0


def test_task_detail_exposes_prompt_free_model_usage_summary(tmp_path):
    from fastapi.testclient import TestClient
    from probatum.api import create_app
    from tests.test_context import Fake, TOKEN

    app = create_app(Fake(), str(tmp_path / "task-usage-api.db"), TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    created = client.post("/tasks", json={"text": "Summarize the key points."})
    assert created.status_code == 200, created.text
    task_id = created.json()["task_id"]
    detail = client.get(f"/tasks/{task_id}")
    assert detail.status_code == 200, detail.text
    usage = detail.json()["model_usage"]
    assert usage["model_calls"] >= 1
    assert usage["model_tokens"] >= 1
    assert "input_tokens" in usage and "output_tokens" in usage
    assert "unallocated_tokens" in usage
