from __future__ import annotations

import copy

import pytest

from probatum.orchestration.plan import build_plan
from probatum.orchestration.workflow_intelligence import resolve_workflow_intelligence, select_execution_batch
from probatum.orchestration.recovery_graph import dependency_recovery_plan


def _base_plan():
    return build_plan({"task_family": "research_report", "brief": "Summarize the supplied source material"})


def test_workflow_policy_never_downgrades_the_assurance_floor():
    plan = _base_plan()
    plan["assurance_profile"] = "LIGHT"
    policy = resolve_workflow_intelligence({}, plan, {}, assurance_floor="STANDARD")
    assert policy["assurance"]["requested_profile"] == "LIGHT"
    assert policy["assurance"]["assurance_floor"] == "STANDARD"
    assert policy["assurance"]["effective_profile"] == "STANDARD"
    assert "blind" not in policy["assurance"]["required_gates"]


def test_workflow_policy_elevates_on_explicit_high_assurance_request():
    plan = _base_plan()
    policy = resolve_workflow_intelligence(
        {"brief": "Perform a high confidence assessment with independent verification"},
        plan, {}, assurance_floor="STANDARD")
    assert policy["assurance"]["effective_profile"] == "STRICT"
    assert policy["assurance"]["blind_required"] is True
    assert "EXPLICIT_HIGH_ASSURANCE_REQUEST" in {x["code"] for x in policy["signals"]}


def test_workflow_policy_elevates_when_context_is_uncertain():
    plan = _base_plan()
    context = {"status": "REVIEW_REQUIRED", "unmatched_mandatory_criteria": ["criterion_2"]}
    policy = resolve_workflow_intelligence({}, plan, context, assurance_floor="STANDARD")
    assert policy["assurance"]["effective_profile"] == "STRICT"
    assert policy["execution"]["max_parallel_nodes"] == 1
    assert "CONTEXT_UNCERTAINTY" in {x["code"] for x in policy["signals"]}


def test_workflow_policy_elevates_on_graph_complexity():
    plan = _base_plan()
    plan["nodes"] = plan["nodes"] + [
        {"id": "extra_one", "capability_id": "requirements_mapper", "depends_on": [], "required": True},
        {"id": "extra_two", "capability_id": "source_inventory", "depends_on": ["extra_one"], "required": True},
        {"id": "extra_three", "capability_id": "requirements_mapper", "depends_on": ["extra_two"], "required": True},
    ]
    spec = {"brief": "Produce a comprehensive project analysis", "criteria": [{"id": f"c{i}", "text": f"criterion {i}"} for i in range(5)]}
    policy = resolve_workflow_intelligence(spec, plan, {}, assurance_floor="STANDARD")
    assert policy["assurance"]["effective_profile"] == "STRICT"
    assert policy["complexity"]["node_count"] >= 10
    assert "HIGH_WORKFLOW_COMPLEXITY" in {x["code"] for x in policy["signals"]}


def test_workflow_policy_uses_serial_execution_for_free_tier_default():
    policy = resolve_workflow_intelligence({}, _base_plan(), {}, assurance_floor="STANDARD")
    assert policy["assurance"]["effective_profile"] == "STANDARD"
    assert policy["execution"]["max_parallel_nodes"] == 1


def test_workflow_policy_respects_explicit_parallelism_override(monkeypatch):
    monkeypatch.setenv("PROBATUM_TASK_MAX_PARALLELISM", "2")
    policy = resolve_workflow_intelligence({}, _base_plan(), {}, assurance_floor="STANDARD")
    assert policy["execution"]["max_parallel_nodes"] == 2


def test_workflow_policy_rejects_unknown_profile():
    plan = _base_plan()
    plan["assurance_profile"] = "ULTRA"
    with pytest.raises(ValueError, match="not registered"):
        resolve_workflow_intelligence({}, plan)


def test_scheduler_prioritizes_longest_remaining_dependency_path():
    plan = {
        "workflow_intelligence": {"execution": {"max_parallel_nodes": 1}},
        "nodes": [
            {"id": "a_short", "depends_on": []},
            {"id": "z_critical", "depends_on": []},
            {"id": "critical_mid", "depends_on": ["z_critical"]},
            {"id": "critical_end", "depends_on": ["critical_mid"]},
        ],
    }
    ready = [plan["nodes"][0], plan["nodes"][1]]
    batch, decision = select_execution_batch(plan, ready, lambda _: True)
    assert [x["id"] for x in batch] == ["z_critical"]
    assert decision["mode"] == "CRITICAL_PATH_SINGLE"


def test_scheduler_bounds_parallel_batch_and_returns_deferred_nodes():
    plan = {
        "workflow_intelligence": {"execution": {"max_parallel_nodes": 2}},
        "nodes": [
            {"id": "a", "depends_on": []},
            {"id": "b", "depends_on": []},
            {"id": "c", "depends_on": []},
        ],
    }
    batch, decision = select_execution_batch(plan, plan["nodes"], lambda _: True)
    assert len(batch) == 2
    assert decision["deferred_node_ids"] == ["c"]


def test_scheduler_serializes_when_no_candidate_is_eligible():
    plan = {"max_parallel_nodes": 4, "nodes": [
        {"id": "a", "depends_on": []}, {"id": "b", "depends_on": []}]}
    batch, decision = select_execution_batch(plan, plan["nodes"], lambda _: False)
    assert len(batch) == 1
    assert decision["mode"] == "CRITICAL_PATH_SERIAL_FALLBACK"


def test_scheduler_rejects_cyclic_graph():
    plan = {"workflow_intelligence": {"execution": {"max_parallel_nodes": 2}}, "nodes": [
        {"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}]}
    with pytest.raises(ValueError, match="cycle"):
        select_execution_batch(plan, plan["nodes"], lambda _: True)


def test_dependency_recovery_preserves_unaffected_completed_branch():
    plan = {"nodes": [
        {"id": "source_a", "depends_on": [], "status": "SUCCEEDED"},
        {"id": "source_b", "depends_on": [], "status": "SUCCEEDED"},
        {"id": "analysis_a", "depends_on": ["source_a"], "status": "FAILED_RETRYABLE"},
        {"id": "write_a", "depends_on": ["analysis_a"], "status": "PENDING"},
        {"id": "write_b", "depends_on": ["source_b"], "status": "SUCCEEDED"},
    ]}
    result = dependency_recovery_plan(plan, "analysis_a", {"category": "RATE_LIMITED", "action": "RETRY_BOUNDED"})
    assert result["retry_node_ids"] == ["analysis_a"]
    assert result["dependent_node_ids"] == ["write_a"]
    assert result["blocked_dependent_node_ids"] == ["write_a"]
    assert set(result["preserved_successful_node_ids"]) == {"source_a", "source_b", "write_b"}
    assert result["operator_intervention_required"] is False


def test_dependency_recovery_escalates_configuration_failure():
    plan = {"nodes": [
        {"id": "root", "depends_on": [], "status": "FAILED_FINAL"},
        {"id": "child", "depends_on": ["root"], "status": "PENDING"},
        {"id": "unrelated", "depends_on": [], "status": "SUCCEEDED"},
    ]}
    result = dependency_recovery_plan(plan, "root", {"category": "CONFIGURATION_MISSING", "action": "CONFIGURATION_REQUIRED"})
    assert result["recommended_strategy"] == "WAIT_FOR_REMEDIATION_OR_TERMINALIZE"
    assert result["operator_intervention_required"] is True
    assert result["blocked_dependent_node_ids"] == ["child"]
    assert result["preserved_successful_node_ids"] == ["unrelated"]


def test_dependency_recovery_does_not_mutate_plan():
    plan = {"nodes": [{"id": "a", "depends_on": [], "status": "FAILED_RETRYABLE"}]}
    before = copy.deepcopy(plan)
    dependency_recovery_plan(plan, "a", {"category": "RATE_LIMITED", "action": "RETRY_BOUNDED"})
    assert plan == before


def test_dependency_recovery_rejects_unknown_failed_node():
    with pytest.raises(ValueError, match="not present"):
        dependency_recovery_plan({"nodes": []}, "missing", {"action": "FAIL_PERMANENT"})


def test_dependency_recovery_rejects_unknown_dependency():
    with pytest.raises(ValueError, match="unknown dependency"):
        dependency_recovery_plan({"nodes": [{"id": "a", "depends_on": ["missing"]}]}, "a", {"action": "FAIL_PERMANENT"})


def test_orchestrator_persists_policy_scheduler_decision_and_assurance_trace(tmp_path):
    import json
    from probatum.assurance.controller import Assurance
    from probatum.context.manager import Context
    from probatum.intent.intake import Intake
    from probatum.kernel.store import Store
    from probatum.orchestration.orchestrator import Orchestrator
    from tests.fakes import Producer, Evaluator, TEXT

    store = Store(str(tmp_path / "probatum-v015-intelligence.db"))
    producer, evaluator = Producer(), Evaluator()
    intake, context = Intake(store, producer), Context(store)
    task_id = intake.receive("Compare two tools using the supplied cost evidence")
    intake.confirm(task_id, intake.draft(task_id)["version"])
    context.add_file(task_id, "comparison.txt", TEXT)
    context.finalize(task_id)

    assembled = Orchestrator(store, producer, planner_enabled=False).run(task_id)
    assert assembled["state"] == "ASSEMBLED"
    plan = assembled["plan"]
    assert plan["workflow_intelligence"]["resolved"] is True
    assert plan["assurance_profile"] == plan["workflow_intelligence"]["assurance"]["effective_profile"]
    wave_rows = [json.loads(a["content"]) for a in store.artifacts(task_id) if a["kind"] == "execution_wave"]
    assert wave_rows
    assert wave_rows[0]["scheduling_decision"]["status"] == "SELECTED"

    final = Assurance(store, producer, evaluator).run(task_id)
    record = next(json.loads(a["content"]) for a in store.artifacts(task_id) if a["node_id"] == "assurance_record")
    assert final["state"] == "FINALIZED"
    assert record["execution_intelligence"]["workflow_policy"]["policy_id"] == "ADAPTIVE_WORKFLOW_INTELLIGENCE_V1"
    assert record["execution_intelligence"]["dependency_recovery_history"] == []


def test_orchestrator_workflow_policy_raises_assurance_for_context_review(tmp_path):
    from probatum.context.manager import Context
    from probatum.intent.intake import Intake
    from probatum.kernel.store import Store
    from probatum.orchestration.orchestrator import Orchestrator
    from tests.fakes import Producer, TEXT

    store = Store(str(tmp_path / "probatum-v015-context-policy.db"))
    producer = Producer()
    intake, context = Intake(store, producer), Context(store)
    task_id = intake.receive("Compare tools based on cost, integrations, and support")
    intake.confirm(task_id, intake.draft(task_id)["version"])
    context.add_file(task_id, "comparison.txt", TEXT)
    ready = context.finalize(task_id)
    # Ensure the test exercises the policy boundary deterministically without
    # pretending lexical coverage is semantic proof.
    manifest = dict(ready.get("manifest", {}))
    manifest["context_sufficiency"] = {
        "status": "REVIEW_REQUIRED", "unmatched_mandatory_criteria": ["c3"]}
    store.save(task_id, ready["version"], ready["state"], {**ready, "manifest": manifest},
               "test: inject explicit context uncertainty")
    planned = Orchestrator(store, producer, planner_enabled=False)._plan_for_task(store.get(task_id))
    assert planned["assurance_profile"] == "STRICT"
    assert planned["workflow_intelligence"]["execution"]["max_parallel_nodes"] == 1


def test_persisted_policy_is_checked_as_part_of_plan_validation():
    from probatum.orchestration.plan import validate_plan
    plan = _base_plan()
    policy = resolve_workflow_intelligence({}, plan, {}, assurance_floor="STANDARD")
    plan["assurance_profile"] = policy["assurance"]["effective_profile"]
    plan["max_parallel_nodes"] = policy["execution"]["max_parallel_nodes"]
    plan["workflow_intelligence"] = policy
    validate_plan(plan)
    plan["max_parallel_nodes"] = 4
    with pytest.raises(ValueError, match="does not match resolved workflow policy"):
        validate_plan(plan)


def test_persisted_policy_rejects_downgraded_assurance_profile():
    from probatum.orchestration.plan import validate_plan
    plan = _base_plan()
    policy = resolve_workflow_intelligence({"brief": "high confidence independent verification"}, plan, {}, assurance_floor="STANDARD")
    plan["assurance_profile"] = policy["assurance"]["effective_profile"]
    plan["max_parallel_nodes"] = policy["execution"]["max_parallel_nodes"]
    plan["workflow_intelligence"] = policy
    plan["workflow_intelligence"]["assurance"]["effective_profile"] = "STANDARD"
    with pytest.raises(ValueError, match="must remain STRICT"):
        validate_plan(plan)


def test_scheduler_does_not_let_parallel_short_branch_leapfrog_critical_path():
    plan = {"workflow_intelligence": {"execution": {"max_parallel_nodes": 3}}, "nodes": [
        {"id": "parallel_short", "depends_on": []},
        {"id": "serial_critical", "depends_on": []},
        {"id": "critical_next", "depends_on": ["serial_critical"]},
        {"id": "critical_last", "depends_on": ["critical_next"]},
    ]}
    ready = [plan["nodes"][0], plan["nodes"][1]]
    batch, decision = select_execution_batch(plan, ready, lambda node: node["id"] != "serial_critical")
    assert [node["id"] for node in batch] == ["serial_critical"]
    assert decision["mode"] == "CRITICAL_PATH_PRIORITY_SERIAL"
