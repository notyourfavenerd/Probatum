from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from probatum.intent.intake import Intake
from probatum.kernel.llm import ModelError, ModelRouter, optional_model_from_env
from probatum.kernel.model_selection import assign_model_tiers, classify_task_complexity, is_high_risk_request
from probatum.kernel.store import Store
from probatum.orchestration.orchestrator import Orchestrator
from probatum.orchestration.plan import build_plan, validate_plan


class Reply(BaseModel):
    answer: str


class StubModel:
    supports_concurrent_requests = True

    def __init__(self, name, answer="ok", error=None):
        self.identity = name
        self.answer = answer
        self.error = error
        self.calls = 0
        self.last_usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}

    def ask(self, system, user, schema):
        self.calls += 1
        if self.error:
            raise self.error
        if "desired_outcome" in getattr(schema, "model_fields", {}):
            return schema(desired_outcome="Summarize the supplied note.",
                          acceptance_criteria=["Accurately summarize the note."],
                          permitted_assumptions=["A concise summary is appropriate."])
        return schema(answer=self.answer)


def test_fast_model_is_optional_and_partial_configuration_fails(monkeypatch):
    for name in ("FAST_BASE_URL", "FAST_API_KEY", "FAST_API_KEY_FILE", "FAST_MODEL"):
        monkeypatch.delenv(name, raising=False)
    assert optional_model_from_env("FAST") is None

    monkeypatch.setenv("FAST_API_KEY", "fast-test-key")
    from probatum.kernel.llm import ModelError
    with pytest.raises(ModelError, match="missing model configuration"):
        optional_model_from_env("FAST")


def test_fast_model_factory_loads_configured_role(monkeypatch):
    monkeypatch.setenv("FAST_BASE_URL", "https://fast.example/v1")
    monkeypatch.setenv("FAST_API_KEY", "fast-test-key")
    monkeypatch.setenv("FAST_MODEL", "small-fast-model")
    model = optional_model_from_env("FAST")
    assert model.identity == "fast.example/small-fast-model"


def test_task_complexity_is_deterministic_and_marks_high_impact_requests():
    simple = classify_task_complexity({"brief": "Summarize this short note."})
    complex_task = classify_task_complexity(
        {"brief": "Prepare a detailed analysis", "criteria": ["a", "b", "c", "d", "e"]},
        source_count=14, source_chars=120_000,
    )
    high_risk = classify_task_complexity({"brief": "Review a production security audit and vulnerabilities."})
    assert simple["level"] == "SIMPLE"
    assert complex_task["level"] == "COMPLEX"
    assert high_risk["level"] == "HIGH_RISK"
    assert is_high_risk_request("Please deploy this to production")


def test_model_tiers_only_assign_fast_to_bounded_outline_step():
    plan = {
        "task_family": "research_report", "assurance_profile": "STANDARD",
        "nodes": [
            {"id": "research", "capability_id": "research_worker"},
            {"id": "outline", "capability_id": "outline_planner"},
            {"id": "write", "capability_id": "report_writer"},
        ],
    }
    selection = assign_model_tiers(plan, {"brief": "Write a detailed comparative report", "criteria": ["a", "b", "c"]},
                                   fast_available=True, source_count=3, source_chars=12000)
    assert [n["model_tier"] for n in plan["nodes"]] == ["STANDARD", "FAST", "STANDARD"]
    assert selection["policy"] == "DETERMINISTIC_MODEL_SELECTION_V1"


def test_strict_or_high_risk_plan_never_uses_fast_tier():
    for assurance, spec in (
        ("STRICT", {"brief": "Write a detailed research report"}),
        ("STANDARD", {"brief": "Conduct a production security audit"}),
    ):
        plan = {"task_family": "research_report", "assurance_profile": assurance,
                "nodes": [{"id": "outline", "capability_id": "outline_planner"}]}
        assign_model_tiers(plan, spec, fast_available=True)
        assert plan["nodes"][0]["model_tier"] == "STANDARD"


def test_intake_uses_fast_only_for_short_simple_low_risk_requests():
    store = Store(":memory:")
    standard, fast = StubModel("standard/model"), StubModel("fast/model")
    intake = Intake(store, standard, fast_model=fast)
    assert isinstance(intake._model_for_request("Summarize this note."), ModelRouter)
    assert intake._model_for_request("Write a comprehensive security audit of the production system.") is standard
    assert intake._model_for_request("Create a detailed comparative analysis with five deliverables.") is standard


def test_intake_actually_uses_fast_model_for_eligible_request():
    store = Store(":memory:")
    standard, fast = StubModel("standard/model"), StubModel("fast/model")
    intake = Intake(store, standard, fast_model=fast)
    task_id = intake.receive("Summarize this short note.")
    drafted = intake.draft(task_id)
    assert drafted["contract"]["desired_outcome"] == "Summarize the supplied note."
    assert fast.calls == 1 and standard.calls == 0


def test_intake_uses_standard_model_for_high_risk_request():
    store = Store(":memory:")
    standard, fast = StubModel("standard/model"), StubModel("fast/model")
    intake = Intake(store, standard, fast_model=fast)
    task_id = intake.receive("Review the production security vulnerabilities.")
    intake.draft(task_id)
    assert standard.calls == 1 and fast.calls == 0


def test_orchestrator_uses_fast_model_for_fast_annotated_node():
    store = Store(":memory:")
    store.create("tier-task", "Create a report", "owner")
    standard, fast = StubModel("standard/model"), StubModel("fast/model")
    orchestrator = Orchestrator(store, standard, fast_model=fast)

    def run_fn(run):
        result = run.model.ask("system", "user", Reply)
        return "test_output", {"answer": result.answer}

    cap = SimpleNamespace(required_input_artifact_kinds=(), output_artifact_kinds=("test_output",), fn=run_fn)
    kind, result = orchestrator._execute_capability_inner(
        store.get("tier-task"), "tier-task",
        {"id": "outline", "capability_id": "outline_planner", "model_tier": "FAST"}, cap,
    )
    assert kind == "test_output" and result["answer"] == "ok"
    assert fast.calls == 1
    assert standard.calls == 0


def test_orchestrator_falls_back_to_standard_after_retryable_fast_failure():
    store = Store(":memory:")
    store.create("tier-fallback-task", "Create a report", "owner")
    standard = StubModel("standard/model", answer="standard answer")
    fast = StubModel("fast.example/model", error=ModelError("provider unavailable", retryable=True))
    orchestrator = Orchestrator(store, standard, fast_model=fast)

    def run_fn(run):
        return "test_output", {"answer": run.model.ask("system", "user", Reply).answer}

    cap = SimpleNamespace(required_input_artifact_kinds=(), output_artifact_kinds=("test_output",), fn=run_fn)
    _, result = orchestrator._execute_capability_inner(
        store.get("tier-fallback-task"), "tier-fallback-task",
        {"id": "outline", "capability_id": "outline_planner", "model_tier": "FAST"}, cap,
    )
    assert result["answer"] == "standard answer"
    assert fast.calls == 1 and standard.calls == 1


def test_task_decomposition_remains_deterministic_without_an_extra_planner_call():
    spec = {"task_family": "research_report", "brief": "Write a short report from supplied sources."}
    plan = build_plan(spec, planner_model=None)
    assert plan["planning_mode"] == "RULE_BASED_ADAPTIVE"
    assert all(node["capability_id"] for node in plan["nodes"])
    assert not plan.get("planner", {}).get("model")


def test_assigned_model_tiers_remain_inside_the_typed_plan_contract():
    spec = {"task_family": "research_report", "brief": "Prepare a detailed comparison",
            "criteria": ["cost", "features", "limits"]}
    plan = build_plan(spec)
    assign_model_tiers(plan, spec, fast_available=True, source_count=3, source_chars=12000)
    validate_plan(plan)
    assert plan["model_selection"]["policy"] == "DETERMINISTIC_MODEL_SELECTION_V1"
    assert next(node for node in plan["nodes"] if node["capability_id"] == "outline_planner")["model_tier"] == "FAST"


def test_worker_factory_loads_optional_fast_tier_without_changing_evaluator(monkeypatch, tmp_path):
    from probatum.workers.service import worker_from_env

    monkeypatch.setenv("PROBATUM_DB", str(tmp_path / "fast-worker.db"))
    monkeypatch.setenv("PRIMARY_BASE_URL", "https://standard.example/v1")
    monkeypatch.setenv("PRIMARY_API_KEY", "standard-test-key")
    monkeypatch.setenv("PRIMARY_MODEL", "standard-model")
    monkeypatch.setenv("FAST_BASE_URL", "https://fast.example/v1")
    monkeypatch.setenv("FAST_API_KEY", "fast-test-key")
    monkeypatch.setenv("FAST_MODEL", "small-model")
    for name in ("EVAL_API_KEY", "EVAL_API_KEY_FILE", "EVAL_MODEL", "BLIND_API_KEY",
                 "BLIND_API_KEY_FILE", "PANEL_API_KEY", "PANEL_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    worker = worker_from_env()
    assert worker.fast_model.identity == "fast.example/small-model"
    assert worker.orchestrator.fast_model is worker.fast_model
    assert worker.evaluator.identity == worker.producer.identity
