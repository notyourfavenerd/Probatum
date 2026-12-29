"""Tests for v0.10 typed capability composition and bounded parallel waves."""
from dataclasses import replace
import tempfile
import threading
import time

from fastapi.testclient import TestClient

from probatum.api.app import create_app

from probatum.orchestration.planner import PlanProposal
from probatum.orchestration.plan import build_plan, validate_plan, validate_family_plan, execution_waves
from probatum.orchestration.registry import CAPS, capability_catalogue
from tests.fakes import Producer, Evaluator, TEXT

TOKEN = "c" * 24
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class ComposerModel:
    identity = "planner.example/composer"

    def ask(self, system, user, schema):
        assert schema is PlanProposal
        return PlanProposal.model_validate({
            "nodes": [
                {"id": "requirements_map", "capability_id": "requirements_mapper", "depends_on": [], "required": True},
                {"id": "source_inventory", "capability_id": "source_inventory", "depends_on": [], "required": True},
                {"id": "research", "capability_id": "research_worker", "depends_on": [], "required": True},
                {"id": "quote_check", "capability_id": "quote_validator", "depends_on": ["research"], "required": True},
                {"id": "requirements_coverage_mapper", "capability_id": "requirements_coverage_mapper",
                 "depends_on": ["requirements_map", "quote_check"], "required": True},
                {"id": "outline_planner", "capability_id": "outline_planner", "depends_on": ["quote_check"], "required": True},
                {"id": "write", "capability_id": "report_writer",
                 "depends_on": ["quote_check", "requirements_map", "source_inventory",
                                "requirements_coverage_mapper", "outline_planner"], "required": True},
                {"id": "check", "capability_id": "citation_validator", "depends_on": ["write"], "required": True},
            ],
            "assurance_profile": "STRICT",
            "rationale": "The task benefits from a requirement map, source inventory, coverage candidate map and structured outline.",
        })


class CaptureProducer(Producer):
    def ask(self, system, user, schema):
        if schema.__name__ == "Report":
            self.report_system, self.report_prompt = system, user
        return super().ask(system, user, schema)


def create_ready_task(tmp_path, model=None):
    model = model or CaptureProducer()
    app = create_app(model=model, evaluator=Evaluator(), db=str(tmp_path / "probatum.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    draft = client.post("/tasks", json={"text": "Compare the supplied tools and assess cost and delivery constraints"}).json()
    task_id = draft["task_id"]
    assert client.post(f"/tasks/{task_id}/confirm", json={"version": draft["version"]}).status_code == 200
    assert client.post(f"/tasks/{task_id}/context/files", json={"filename": "notes.txt", "text": TEXT}).status_code == 200
    assert client.post(f"/tasks/{task_id}/context/finalize", json={}).status_code == 200
    return client, task_id, model


def test_default_composition_contains_typed_preflight_and_coverage_capabilities():
    plan = build_plan({"brief": "Compare supplied information", "criteria": [{"id": "c1", "text": "cost"}]})
    nodes = {n["id"]: n for n in plan["nodes"]}
    assert {"requirements_map", "source_inventory", "research", "quote_check",
            "requirements_coverage_mapper", "write", "check"} <= set(nodes)
    assert nodes["requirements_coverage_mapper"]["depends_on"] == ["requirements_map", "quote_check"]
    assert set(nodes["write"]["depends_on"]) == {
        "requirements_map", "source_inventory", "quote_check", "requirements_coverage_mapper", "outline_planner"
    }
    assert plan["schema_version"] == "3.0"
    assert plan["composition_mode"] == "CAPABILITY_DAG"
    validate_plan(plan)
    validate_family_plan(plan)


def test_composer_accepts_registered_extensions_and_preserves_assurance_path():
    plan = build_plan({"brief": "Comprehensive compare and evaluate", "task_family": "research_report",
                       "criteria": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]},
                      planner_model=ComposerModel())
    assert plan["planning_mode"] == "LLM_BOUNDED"
    assert plan["assurance_profile"] == "STRICT"
    assert set(plan["planner"]["selected_extensions"]) == {
        "requirements_map", "source_inventory", "requirements_coverage_mapper"
    }
    validate_plan(plan)
    validate_family_plan(plan)


def test_typed_artifact_validation_rejects_missing_transitive_input():
    plan = build_plan({"brief": "Compare tools"})
    coverage = next(n for n in plan["nodes"] if n["id"] == "requirements_coverage_mapper")
    coverage["depends_on"] = ["quote_check"]  # requirement_map is no longer an ancestor
    with __import__("pytest").raises(ValueError, match="required upstream artifact kinds"):
        validate_plan(plan)


def test_catalogue_exposes_composition_and_typed_io_metadata():
    rows = {x["capability_id"]: x for x in capability_catalogue("research_report")}
    assert rows["requirements_coverage_mapper"]["required_input_artifact_kinds"] == ["requirement_map", "validation"]
    assert rows["requirements_coverage_mapper"]["composition_extension"] is True
    assert rows["source_inventory"]["requires_model"] is False
    assert rows["report_writer"]["optional_input_artifact_kinds"] == [
        "outline", "source_inventory", "requirement_map", "coverage_matrix"
    ]


def test_writer_receives_typed_requirement_source_and_coverage_inputs(tmp_path):
    client, task_id, model = create_ready_task(tmp_path)
    response = client.post(f"/tasks/{task_id}/run", json={})
    assert response.status_code == 202, response.text
    task = client.get(f"/tasks/{task_id}").json()
    assert task["state"] == "FINALIZED"
    prompt = model.report_prompt
    # The confirmed criteria travel in the shared system prefix; repeating the full map
    # would add tokens without adding information to the report writer.
    assert "CRITERIA:\n- c1: costs" in model.report_system
    assert "CONFIRMED REQUIREMENT MAP" not in model.report_system
    assert "CONFIRMED REQUIREMENT MAP" not in prompt
    assert "SOURCE INVENTORY" in prompt
    assert "LEXICAL COVERAGE HINTS" in prompt
    artifacts = {a["node_id"]: a for a in task["artifacts"]}
    assert artifacts["requirements_coverage_mapper"]["kind"] == "coverage_matrix"
    coverage = artifacts["requirements_coverage_mapper"]["content"]
    assert coverage["semantic_verification"] == "NOT_PERFORMED"


def test_independent_preflight_capabilities_execute_in_parallel(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_TASK_MAX_PARALLELISM", "2")
    lock = threading.Lock()
    state = {"active": 0, "maximum": 0}

    def wrap(fn):
        def tracked(run):
            with lock:
                state["active"] += 1
                state["maximum"] = max(state["maximum"], state["active"])
            try:
                time.sleep(0.08)
                return fn(run)
            finally:
                with lock:
                    state["active"] -= 1
        return tracked

    monkeypatch.setitem(CAPS, "requirements_mapper", replace(CAPS["requirements_mapper"], fn=wrap(CAPS["requirements_mapper"].fn)))
    monkeypatch.setitem(CAPS, "source_inventory", replace(CAPS["source_inventory"], fn=wrap(CAPS["source_inventory"].fn)))
    client, task_id, _ = create_ready_task(tmp_path, Producer())
    response = client.post(f"/tasks/{task_id}/run", json={})
    assert response.status_code == 202, response.text
    assert client.get(f"/tasks/{task_id}").json()["state"] == "FINALIZED"
    assert state["maximum"] >= 2


def test_model_capabilities_are_only_parallelized_when_adapter_declares_support():
    from probatum.orchestration.orchestrator import Orchestrator
    from probatum.kernel.llm import ModelError

    class NoConcurrentModel:
        identity = "test/no-concurrency"
        def ask(self, *args, **kwargs):
            raise ModelError("unused")

    from probatum.kernel.store import Store
    store = Store(tempfile.mkdtemp() + "/state.db")
    instance = Orchestrator(store, NoConcurrentModel())
    node = {"capability_id": "research_worker"}
    assert instance._parallel_eligible(node) is False
    class ConcurrentModel(NoConcurrentModel):
        supports_concurrent_requests = True
    concurrent = Orchestrator(store, ConcurrentModel())
    assert concurrent._parallel_eligible(node) is True


def test_execution_wave_preview_reports_dependencies_and_parallel_candidates():
    plan = build_plan({"brief": "Summarize the supplied information"})
    waves = execution_waves(plan)
    assert {"requirements_map", "source_inventory", "research"} == set(waves[0]["node_ids"])
    assert {"requirements_map", "source_inventory", "research"} == set(waves[0]["parallel_safe_candidates"])
    assert "quote_check" in waves[1]["node_ids"]
    assert waves[2]["node_ids"] == ["requirements_coverage_mapper"]
    assert waves[3]["node_ids"] == ["write"]
    assert waves[-1]["node_ids"] == ["check"]


def test_capability_catalogue_can_be_filtered_by_task_family(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "catalogue.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    response = client.get("/capabilities?task_family=software_project_review")
    assert response.status_code == 200
    body = response.json()
    ids = {x["capability_id"] for x in body["capabilities"]}
    assert "software_project_review_worker" in ids
    assert "research_worker" not in ids
    assert body["selected_task_family"] == "software_project_review"
    assert client.get("/capabilities?task_family=unknown").status_code == 422


def test_model_and_deterministic_capabilities_overlap_only_with_concurrent_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_TASK_MAX_PARALLELISM", "2")
    lock = threading.Lock()
    state = {"active": 0, "maximum": 0}

    def wrap(fn):
        def tracked(run):
            with lock:
                state["active"] += 1
                state["maximum"] = max(state["maximum"], state["active"])
            try:
                time.sleep(0.08)
                return fn(run)
            finally:
                with lock:
                    state["active"] -= 1
        return tracked

    monkeypatch.setitem(CAPS, "requirements_coverage_mapper",
                        replace(CAPS["requirements_coverage_mapper"], fn=wrap(CAPS["requirements_coverage_mapper"].fn)))
    monkeypatch.setitem(CAPS, "outline_planner",
                        replace(CAPS["outline_planner"], fn=wrap(CAPS["outline_planner"].fn)))

    class ConcurrentProducer(Producer):
        supports_concurrent_requests = True

    client, task_id, _ = create_ready_task(tmp_path, ConcurrentProducer())
    response = client.post(f"/tasks/{task_id}/run", json={})
    assert response.status_code == 202, response.text
    assert client.get(f"/tasks/{task_id}").json()["state"] == "FINALIZED"
    assert state["maximum"] >= 2
