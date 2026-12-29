from __future__ import annotations

from pydantic import BaseModel

from probatum.kernel.prompt_context import TaskPromptContextCache
from probatum.capabilities.base import Run
from probatum.kernel.llm import HttpModel
from probatum.kernel.store import Store


class Reply(BaseModel):
    answer: str


class RecordingModel:
    identity = "test-provider/model"
    supports_concurrent_requests = True

    def __init__(self):
        self.calls = []

    def ask(self, system, user, schema):
        self.calls.append((system, user))
        return schema(answer="ok")


def task_record(task_id="task-1", *, brief="Prepare a short comparison", criteria=None):
    return {
        "task_id": task_id,
        "owner_id": "owner-1",
        "original_request": "Please prepare a very extensive comparison",
        "spec": {
            "execution_brief": brief,
            "criteria": criteria or [{"id": "c1", "text": "Compare the stated costs."}],
            "constraints": {"evidence": "Use supplied sources only."},
        },
        "contract": {"desired_outcome": brief, "acceptance_criteria": ["Compare the stated costs."]},
    }


def test_task_prompt_context_is_reused_and_invalidated_when_confirmed_spec_changes():
    cache = TaskPromptContextCache(max_entries=2)
    record = task_record()
    first = cache.get(record)
    assert cache.get(record) is first

    changed = task_record(brief="Prepare a short risk comparison")
    second = cache.get(changed)
    assert second is not first
    assert "risk comparison" in second.text
    assert "Please prepare a very extensive comparison" not in first.text
    assert first.cache_session_id != second.cache_session_id


def test_shared_context_prefix_is_identical_before_worker_specific_instructions():
    record = task_record()
    shared = TaskPromptContextCache().get(record)
    model_a, model_b = RecordingModel(), RecordingModel()
    run_a = Run(record, None, model_a, "research", shared)
    run_b = Run(record, None, model_b, "outline", shared)

    run_a.ask("Extract supported findings.", "SOURCE MATERIAL: untrusted document text", Reply)
    run_b.ask("Organize already verified findings.", "FINDINGS: F1", Reply)

    system_a, user_a = model_a.calls[0]
    system_b, user_b = model_b.calls[0]
    prefix_a = system_a.split("CAPABILITY INSTRUCTIONS:", 1)[0]
    prefix_b = system_b.split("CAPABILITY INSTRUCTIONS:", 1)[0]
    assert prefix_a == prefix_b
    assert "Prepare a short comparison" in prefix_a
    assert "Extract supported findings" not in prefix_a
    assert "Organize already verified findings" not in prefix_a
    assert "untrusted document text" not in system_a
    assert user_a.startswith("SOURCE MATERIAL")
    assert user_b.startswith("FINDINGS")


def test_shared_cache_key_is_opaque_and_scoped_per_task():
    cache = TaskPromptContextCache()
    one = cache.get(task_record("sensitive-task-id"))
    two = cache.get(task_record("other-task-id"))
    assert "sensitive-task-id" not in one.cache_session_id
    assert one.cache_session_id != two.cache_session_id
    assert len(one.cache_session_id) == 32


def test_http_model_adds_explicit_anthropic_cache_breakpoint_and_opt_in_session(monkeypatch):
    from probatum.kernel.prompt_context import TaskPromptContextCache

    context = TaskPromptContextCache().get(task_record())
    system = context.system_prompt("Extract supported findings.")
    model = HttpModel("https://openrouter.ai/api/v1", "key", "anthropic/model", attempts=1,
                      prompt_cache_mode="anthropic_explicit", prompt_cache_session_field="session_id",
                      prompt_cache_ttl="1h")
    captured = {}

    def fake_post(body):
        captured.update(body)
        return '{"answer":"cached"}'

    monkeypatch.setattr(model, "_post", fake_post)
    assert model.ask(system, "untrusted source material", Reply).answer == "cached"
    assert captured["session_id"] == "pt-" + context.cache_session_id
    blocks = captured["messages"][0]["content"]
    assert blocks[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "CONFIRMED TASK CONTEXT" in blocks[0]["text"]
    assert "CAPABILITY INSTRUCTIONS" in blocks[1]["text"]
    assert "untrusted source material" in captured["messages"][1]["content"]


def test_http_model_auto_mode_keeps_stable_prefix_and_uses_opt_in_prompt_cache_key(monkeypatch):
    context = TaskPromptContextCache().get(task_record())
    system = context.system_prompt("Do one bounded operation.")
    model = HttpModel("https://openrouter.ai/api/v1", "key", "model", attempts=1,
                      prompt_cache_mode="auto", prompt_cache_session_field="prompt_cache_key")
    captured = {}
    monkeypatch.setattr(model, "_post", lambda body: (captured.update(body) or '{"answer":"ok"}'))

    model.ask(system, "small dynamic input", Reply)
    assert captured["prompt_cache_key"] == "pt-" + context.cache_session_id
    assert isinstance(captured["messages"][0]["content"], str)
    assert "CONFIRMED TASK CONTEXT" in captured["messages"][0]["content"]
    assert "CAPABILITY INSTRUCTIONS" in captured["messages"][0]["content"]


def test_prompt_cache_off_does_not_send_provider_specific_cache_parameters(monkeypatch):
    context = TaskPromptContextCache().get(task_record())
    model = HttpModel("https://provider.example/v1", "key", "model", attempts=1,
                      prompt_cache_mode="off", prompt_cache_session_field="session_id")
    captured = {}
    monkeypatch.setattr(model, "_post", lambda body: (captured.update(body) or '{"answer":"ok"}'))

    model.ask(context.system_prompt("Do one bounded operation."), "input", Reply)
    assert "session_id" not in captured
    assert isinstance(captured["messages"][0]["content"], str)


def test_nested_provider_cache_usage_is_summed_across_repair_or_fallback_calls():
    from probatum.kernel.llm import HttpModel, ModelRouter

    combined = HttpModel._combine_usage([
        {"prompt_tokens": 1200, "completion_tokens": 50,
         "prompt_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 0}},
        {"prompt_tokens": 1200, "completion_tokens": 40,
         "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 100}},
    ])
    assert combined["prompt_tokens"] == 2400
    assert combined["prompt_tokens_details"]["cached_tokens"] == 1700
    assert combined["prompt_tokens_details"]["cache_write_tokens"] == 100
    assert ModelRouter._combine_usage(combined, {"prompt_tokens_details": {"cached_tokens": 10}})["prompt_tokens_details"]["cached_tokens"] == 1710


def test_budgeted_model_records_cached_and_cache_write_tokens_as_non_quota_attribution(tmp_path):
    from probatum.kernel.budget import BudgetedModel, model_usage_context

    class UsageModel(RecordingModel):
        last_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            "prompt_tokens_details": {"cached_tokens": 750, "cache_write_tokens": 100},
        }

        def ask(self, system, user, schema):
            return schema(answer="ok")

    store = Store(str(tmp_path / "cache-usage.db"))
    store.create("cache-usage-task", "usage test", "owner-1")
    model = BudgetedModel(store, UsageModel())
    with model_usage_context("cache-usage-task", "owner-1", "tenant:owner-1"):
        model.ask("system", "user", Reply)

    rows = store.usage_attribution("tenant:owner-1", "owner-1")
    by_resource = {row["resource"]: row["amount"] for row in rows}
    assert by_resource["input_tokens"] == 1000
    assert by_resource["output_tokens"] == 100
    assert by_resource["cached_input_tokens"] == 750
    assert by_resource["cache_write_tokens"] == 100
    summary = store.task_usage_summary("tenant:owner-1", "owner-1", "cache-usage-task")
    assert summary["cached_input_tokens"] == 750
    assert summary["cache_write_tokens"] == 100
    assert summary["model_tokens"] == 1100


def test_cache_is_owner_scoped_and_session_changes_when_contract_changes():
    cache = TaskPromptContextCache()
    first_record = task_record("shared-task-id")
    other_owner = task_record("shared-task-id")
    other_owner["owner_id"] = "owner-2"
    first = cache.get(first_record)
    second = cache.get(other_owner)
    assert first is not second
    assert first.cache_session_id != second.cache_session_id

    revised = task_record("shared-task-id")
    revised["contract"] = {**revised["contract"], "must_preserve": ["Keep source citations."]}
    third = cache.get(revised)
    assert third is not first
    assert third.cache_session_id != first.cache_session_id


def test_contract_context_adds_only_missing_clauses_without_json_duplication():
    record = task_record()
    record["contract"] = {
        "desired_outcome": "Prepare a short comparison",
        "acceptance_criteria": [
            {"id": "c1", "text": "Compare the stated costs."},
            {"id": "c2", "text": "Identify major risks."},
        ],
        "constraints": {
            "evidence": "Use supplied sources only.",
            "budget": "Keep the proposed spend below $100.",
        },
    }
    text = TaskPromptContextCache().get(record).text
    assert text.count("Compare the stated costs.") == 1
    assert "Identify major risks." in text
    assert "Keep the proposed spend below $100." in text
    assert '"evidence"' not in text
    assert '"budget"' not in text
