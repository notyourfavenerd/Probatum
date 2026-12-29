"""Task-family classification, bounded planning and family execution tests."""
import tempfile

from fastapi.testclient import TestClient

from probatum.api.app import create_app
from probatum.orchestration.plan import build_plan, validate_plan, validate_family_plan
from probatum.orchestration.planner import PlanProposal
from probatum.kernel.task_families import classify_task, catalogue
from tests.fakes import Evaluator, Producer, TEXT

TOKEN = "p" * 24


class ValidPlanner:
    identity = "planner.example/plan-model"

    def ask(self, system, user, schema):
        assert schema is PlanProposal
        return PlanProposal.model_validate({
            "nodes": [
                {"id": "research", "capability_id": "software_project_review_worker", "depends_on": [], "required": True},
                {"id": "quote_check", "capability_id": "quote_validator", "depends_on": ["research"], "required": True},
                {"id": "outline_planner", "capability_id": "outline_planner", "depends_on": ["quote_check"], "required": True},
                {"id": "write", "capability_id": "report_writer", "depends_on": ["quote_check", "outline_planner"], "required": True},
                {"id": "check", "capability_id": "citation_validator", "depends_on": ["write"], "required": True},
            ],
            "assurance_profile": "STRICT",
            "rationale": "Static review with explicit sections and strict verification.",
        })


class PlannerProducer(Producer):
    identity = "producer.example/production-model"

    def ask(self, system, user, schema):
        if schema is PlanProposal:
            return PlanProposal.model_validate({
                "nodes": [
                    {"id": "research", "capability_id": "research_worker", "depends_on": [], "required": True},
                    {"id": "quote_check", "capability_id": "quote_validator", "depends_on": ["research"], "required": True},
                    {"id": "outline_planner", "capability_id": "outline_planner", "depends_on": ["quote_check"], "required": True},
                    {"id": "write", "capability_id": "report_writer", "depends_on": ["quote_check", "outline_planner"], "required": True},
                    {"id": "check", "capability_id": "citation_validator", "depends_on": ["write"], "required": True},
                ],
                "assurance_profile": "STANDARD",
                "rationale": "Short, direct research task; use the compact assurance workflow.",
            })
        return super().ask(system, user, schema)


class DowngradingPlanner(ValidPlanner):
    def ask(self, system, user, schema):
        result = super().ask(system, user, schema)
        return PlanProposal.model_validate({**result.model_dump(), "assurance_profile": "LIGHT"})


class MaliciousPlanner:
    identity = "planner.example/untrusted"

    def ask(self, system, user, schema):
        return schema.model_validate({
            "nodes": [
                {"id": "research", "capability_id": "shell_executor", "depends_on": [], "required": True},
                {"id": "quote_check", "capability_id": "quote_validator", "depends_on": ["research"], "required": True},
                {"id": "write", "capability_id": "report_writer", "depends_on": ["quote_check"], "required": True},
                {"id": "check", "capability_id": "citation_validator", "depends_on": ["write"], "required": True},
            ],
            "assurance_profile": "LIGHT",
            "rationale": "try an unregistered capability",
        })


def test_classifies_software_project_from_request_and_source_refs():
    result = classify_task({"brief": "Review this codebase", "original_request": "Find bugs and review the codebase"},
                           [{"ref": "src/app.py"}, {"ref": "tests/test_app.py"}])
    assert result["family_id"] == "software_project_review"
    assert result["confidence"] > 0.9


def test_classifies_structured_document_analysis():
    result = classify_task({"brief": "Analyze this document and extract the requirements",
                            "original_request": "Analyze this document and extract the requirements"},
                           [{"ref": "brief.pdf#page=1"}])
    assert result["family_id"] == "structured_document_analysis"


def test_unknown_or_generic_task_uses_research_report_family():
    result = classify_task({"brief": "Compare these options", "original_request": "Compare these options"},
                           [{"ref": "notes.txt"}])
    assert result["family_id"] == "research_report"


def test_family_catalogue_exposes_only_registered_families():
    assert {x["family_id"] for x in catalogue()} == {
        "research_report", "structured_document_analysis", "software_project_review",
        "content_transformation", "structured_data_analysis", "project_planning", "reasoned_answer"
    }


def test_bounded_planner_can_propose_valid_family_dag():
    plan = build_plan({"brief": "Comprehensive codebase review", "task_family": "software_project_review",
                       "criteria": [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]}, planner_model=ValidPlanner())
    assert plan["planning_mode"] == "LLM_BOUNDED"
    assert plan["task_family"] == "software_project_review"
    assert plan["assurance_profile"] == "STRICT"
    assert "outline_planner" in {n["id"] for n in plan["nodes"]}
    validate_plan(plan)
    validate_family_plan(plan)


def test_bounded_planner_cannot_downgrade_deterministic_strict_policy():
    plan = build_plan({"brief": "Production readiness audit of this codebase", "task_family": "software_project_review",
                       "criteria": [{"id": "c1", "text": "bugs"}, {"id": "c2", "text": "test coverage"},
                                    {"id": "c3", "text": "security risks"}]}, planner_model=DowngradingPlanner())
    assert plan["planning_mode"] == "LLM_BOUNDED"
    assert plan["assurance_profile"] == "STRICT"


def test_invalid_planner_proposal_falls_back_to_safe_deterministic_graph():
    plan = build_plan({"brief": "Review this codebase", "task_family": "software_project_review"},
                      planner_model=MaliciousPlanner())
    assert plan["planning_mode"] == "RULE_BASED_FALLBACK"
    assert plan["assurance_profile"] == "STANDARD"  # model cannot downgrade or weaken an enforced profile
    assert all(n["capability_id"] != "shell_executor" for n in plan["nodes"])
    validate_family_plan(plan)


def _make_task(client: TestClient, request: str, filename: str):
    draft = client.post("/tasks", json={"text": request}).json()
    task_id = draft["task_id"]
    confirmed = client.post(f"/tasks/{task_id}/confirm", json={"version": draft["version"]})
    assert confirmed.status_code == 200, confirmed.text
    upload = client.post(f"/tasks/{task_id}/context/files", json={"filename": filename, "text": TEXT})
    assert upload.status_code == 200, upload.text
    finalized = client.post(f"/tasks/{task_id}/context/finalize", json={})
    assert finalized.status_code == 200, finalized.text
    result = client.post(f"/tasks/{task_id}/run", json={})
    assert result.status_code == 202, result.text
    return client.get(f"/tasks/{task_id}").json()


def test_document_analysis_family_executes_through_common_assurance_path(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "document.db"), token=TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    task = _make_task(client, "Analyze this document and extract the key requirements", "brief.md")
    assert task["plan"]["task_family"] == "structured_document_analysis"
    assert next(n for n in task["plan"]["nodes"] if n["id"] == "research")["capability_id"] == "document_analysis_worker"
    assert task["state"] == "FINALIZED"
    assurance = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert assurance["task_family"] == "structured_document_analysis"


def test_software_review_family_executes_without_running_uploaded_code(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "software.db"), token=TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    task = _make_task(client, "Review this codebase and find bugs", "src/main.py")
    assert task["plan"]["task_family"] == "software_project_review"
    research_node = next(n for n in task["plan"]["nodes"] if n["id"] == "research")
    assert research_node["capability_id"] == "software_project_review_worker"
    assert task["state"] == "FINALIZED"
    finding_artifact = next(a["content"] for a in task["artifacts"] if a["node_id"] == "research")
    assert finding_artifact["extraction_mode"] == "STATIC_SOFTWARE_PROJECT_REVIEW"


def test_api_exposes_task_family_catalogue(tmp_path):
    app = create_app(model=Producer(), db=str(tmp_path / "catalogue.db"), token=TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    response = client.get("/task-families")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 7


def test_api_worker_uses_bounded_llm_plan_when_enabled(tmp_path):
    app = create_app(model=PlannerProducer(), evaluator=Evaluator(), db=str(tmp_path / "planner-api.db"),
                     token=TOKEN, planner_enabled=True)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    task = _make_task(client, "Compare tools using the supplied evidence", "notes.txt")
    assert task["state"] == "FINALIZED"
    assert task["plan"]["planning_mode"] == "LLM_BOUNDED"
    assert task["plan"]["planner"]["rationale"].startswith("Short, direct")


def test_reusable_skill_manifest_pins_task_family_and_version():
    from probatum.skills.manifest import build_manifest

    rec = {
        "state": "FINALIZED",
        "task_id": "task-family-001",
        "original_request": "Analyze this project code and identify defects.",
        "contract": {"desired_outcome": "A source-grounded static software review"},
        "spec": {"task_family": "software_project_review"},
        "plan": {
            "task_family_version": "1.0",
            "assurance_profile": "STRICT",
            "nodes": [
                {"id": "research", "capability_id": "software_project_review_worker", "capability_version": "1.0",
                 "depends_on": [], "required": True},
                {"id": "quote_check", "capability_id": "quote_validator", "capability_version": "1.0",
                 "depends_on": ["research"], "required": True},
                {"id": "write", "capability_id": "report_writer", "capability_version": "1.0",
                 "depends_on": ["quote_check"], "required": True},
                {"id": "check", "capability_id": "citation_validator", "capability_version": "1.1",
                 "depends_on": ["write"], "required": True},
            ],
        },
    }
    record = {"final_status": "VERIFIED_COMPLETE"}
    sources = [{"source_id": "src-1", "sha256": "abc123", "kind": "file", "chars": 100}]
    manifest = build_manifest(rec, record, sources, "Static code review")
    assert manifest["task_family"] == "software_project_review"
    assert manifest["task_family_version"] == "1.0"
