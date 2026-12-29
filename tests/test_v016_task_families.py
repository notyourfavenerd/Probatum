"""v0.16 family acceptance: classification, parsers, DAGs, execution and assurance."""
import json
import re

import pytest
from fastapi.testclient import TestClient

from probatum.agents.v016 import (
    ProjectPlanDraft, TransformationDraft, _json_records, _parse_dataset,
    MAX_DATA_ROWS, _profile_dataset,
)
from probatum.api.app import create_app
from probatum.assurance.family import FamilyReview
from probatum.evaluators.blind import BlindReview
from probatum.orchestration.plan import build_plan, validate_plan, validate_family_plan
from probatum.kernel.task_families import classify_task, catalogue
from tests.fakes import Producer as BaseProducer

TOKEN = "v016-acceptance-token-123456"


class V016Producer(BaseProducer):
    identity = "producer.example/v016"

    def __init__(self, transformation=None):
        super().__init__()
        self.transformation = transformation or "Amina Bello may deliver 12 reports by 30 June 2027 [1]."

    def ask(self, system, user, schema):
        if schema is TransformationDraft:
            return TransformationDraft(transformed_content=self.transformation, operation="rewrite", output_format="Markdown")
        if schema is ProjectPlanDraft:
            return ProjectPlanDraft.model_validate({
                "title": "Community Research Launch",
                "objectives": ["Launch a bounded community research programme"],
                "scope_in": ["Recruit participants", "Collect responses", "Publish a findings summary"],
                "scope_out": ["Automated participant outreach"],
                "milestones": [
                    {"id": "design", "title": "Design", "description": "Confirm the research design.",
                     "depends_on": [], "deliverables": ["Research protocol"],
                     "acceptance_criteria": ["Protocol approved"], "duration_assumption": "Two weeks, assumption only"},
                    {"id": "fieldwork", "title": "Fieldwork", "description": "Collect participant responses.",
                     "depends_on": ["design"], "deliverables": ["Response dataset"],
                     "acceptance_criteria": ["Collection log complete"], "duration_assumption": "Four weeks, assumption only"},
                ],
                "deliverables": ["Research protocol", "Response dataset", "Findings summary"],
                "risks": [{"risk": "Low participation", "impact": "Incomplete coverage", "mitigation": "Review recruitment approach"}],
                "resource_assumptions": ["A project coordinator is available; this is an assumption."],
                "timeline_assumptions": ["Durations require confirmation before scheduling."],
                "acceptance_criteria": ["Protocol approved", "Dataset reviewed", "Summary delivered"],
                "decisions_required": ["Confirm participant eligibility"], "execution_mode": "PLAN_ONLY",
            })
        return super().ask(system, user, schema)


class IndependentBlindReviewer:
    identity = "blind.example/v016-blind-review"

    def ask(self, system, user, schema):
        if schema is BlindReview:
            return BlindReview(status="PASS", findings=[], limitations=[])
        raise AssertionError(schema)


class IndependentReviewer:
    identity = "evaluator.example/v016-review"

    def ask(self, system, user, schema):
        if schema is FamilyReview:
            payload = json.loads(user)
            rows = payload.get("criteria", [])
            return FamilyReview(status="PASS", criteria=[
                {"criterion_id": row["id"], "verdict": "MET", "note": "Supported by the submitted family artifact."}
                for row in rows
            ], summary="The family artifact meets the criteria represented in the supplied evidence.")
        raise AssertionError(schema)


def _api_task(tmp_path, request, filename, source_text, producer=None, evaluator=None, blind_evaluator=None):
    app = create_app(model=producer or V016Producer(), evaluator=evaluator or IndependentReviewer(),
                     blind_evaluator=blind_evaluator,
                     db=str(tmp_path / (filename.replace('.', '_') + ".db")), token=TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    draft = client.post("/tasks", json={"text": request})
    assert draft.status_code == 200, draft.text
    task_id = draft.json()["task_id"]
    confirmed = client.post(f"/tasks/{task_id}/confirm", json={"version": draft.json()["version"]})
    assert confirmed.status_code == 200, confirmed.text
    uploaded = client.post(f"/tasks/{task_id}/context/files", json={"filename": filename, "text": source_text})
    assert uploaded.status_code == 200, uploaded.text
    finalized = client.post(f"/tasks/{task_id}/context/finalize", json={})
    assert finalized.status_code == 200, finalized.text
    run = client.post(f"/tasks/{task_id}/run", json={})
    assert run.status_code == 202, run.text
    task = client.get(f"/tasks/{task_id}").json()
    return client, task


def test_seven_families_are_registered_and_api_exposed(tmp_path):
    expected = {"research_report", "structured_document_analysis", "software_project_review",
                "content_transformation", "structured_data_analysis", "project_planning", "reasoned_answer"}
    assert {x["family_id"] for x in catalogue()} == expected
    app = create_app(model=V016Producer(), db=str(tmp_path / "catalog.db"), token=TOKEN)
    client = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
    response = client.get("/task-families")
    assert response.status_code == 200
    assert {x["family_id"] for x in response.json()["items"]} == expected


def test_classification_specialized_intents_and_false_positive_guards():
    assert classify_task({"brief": "Rewrite this document in a simpler style"}, [{"ref": "notes.md"}])["family_id"] == "content_transformation"
    assert classify_task({"brief": "Analyze this CSV dataset for missing values"}, [{"ref": "sales.csv"}])["family_id"] == "structured_data_analysis"
    assert classify_task({"brief": "Create a project plan with milestones and risks"})["family_id"] == "project_planning"
    assert classify_task({"brief": "Review the codebase for bugs"}, [{"ref": "src/app.py"}])["family_id"] == "software_project_review"
    assert classify_task({"brief": "Analyze this document for contract obligations"}, [{"ref": "contract.pdf"}])["family_id"] == "structured_document_analysis"
    # A generic request and a data file suffix alone must not imply data analysis.
    assert classify_task({"brief": "Explain what this file contains"}, [{"ref": "data.csv"}])["family_id"] == "research_report"
    assert classify_task({"brief": "Rewrite this CSV as a short explanation"}, [{"ref": "data.csv"}])["family_id"] == "content_transformation"


def test_family_specific_graphs_are_validated_and_cannot_be_weakened():
    expected = {
        "content_transformation": {"transform", "fidelity", "render"},
        "structured_data_analysis": {"profile", "narrative", "validate"},
        "project_planning": {"plan", "plan_validate", "render"},
    }
    for family, node_ids in expected.items():
        plan = build_plan({"brief": "perform task", "task_family": family})
        validate_plan(plan); validate_family_plan(plan)
        assert {n["id"] for n in plan["nodes"]} == node_ids
        broken = json.loads(json.dumps(plan))
        broken["nodes"][-1]["required"] = False
        with pytest.raises(ValueError):
            validate_family_plan(broken)
    project = build_plan({"brief": "plan project", "task_family": "project_planning"})
    project["execution_mode"] = "EXECUTE"
    with pytest.raises(ValueError, match="PLAN_ONLY"):
        validate_family_plan(project)


def test_content_transformation_runs_fidelity_and_family_assurance(tmp_path):
    source = "Amina Bello may deliver 12 reports by 30 June 2027 [1]."
    client, task = _api_task(tmp_path, "Rewrite this text in a clearer style", "brief.md", source)
    assert task["state"] == "FINALIZED"
    assert task["plan"]["task_family"] == "content_transformation"
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["task_family"] == "content_transformation"
    assert record["gate_results"]["literal_fidelity"] == "PASS"
    assert record["gate_results"]["semantic_fidelity"] == "PASS"
    assert "Amina Bello" in record["deliverable"]["markdown"]


def test_content_transformation_fails_literal_fidelity_when_number_is_dropped(tmp_path):
    source = "Amina Bello may deliver 12 reports by 30 June 2027 [1]."
    producer = V016Producer(transformation="Amina Bello will deliver reports by June 2027.")
    _, task = _api_task(tmp_path, "Rewrite this text in a clearer style", "brief.md", source, producer=producer)
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["gate_results"]["literal_fidelity"] == "FAIL"
    assert record["final_status"] == "REVIEW_REQUIRED"


def test_structured_data_analysis_csv_executes_deterministically(tmp_path):
    csv_text = "name,score,age\nAda,10,31\nBen,,28\nCy,14,\n"
    _, task = _api_task(tmp_path, "Analyze this CSV dataset and summarize its descriptive statistics", "scores.csv", csv_text)
    assert task["state"] == "FINALIZED"
    assert task["plan"]["task_family"] == "structured_data_analysis"
    profile = next(a["content"] for a in task["artifacts"] if a["node_id"] == "profile")
    score = next(c for c in profile["profiles"][0]["columns"] if c["name"] == "score")
    assert score["inferred_type"] == "integer"
    assert score["missing"] == 1
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["gate_results"]["data_integrity"] == "PASS"
    assert "mean 12.0" in record["deliverable"]["markdown"]


def test_project_planning_generates_valid_plan_only_proposal(tmp_path):
    _, task = _api_task(tmp_path, "Create a project plan with milestones, dependencies and risks", "context.md", "The project is a community research launch.")
    assert task["state"] == "FINALIZED"
    assert task["plan"]["task_family"] == "project_planning"
    assert task["plan"]["execution_mode"] == "PLAN_ONLY"
    plan_artifact = next(a["content"] for a in task["artifacts"] if a["node_id"] == "plan")
    assert plan_artifact["execution_mode"] == "PLAN_ONLY"
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["gate_results"]["plan_only_boundary"] == "PASS"
    assert "does not authorize or execute actions" in record["deliverable"]["markdown"]


@pytest.mark.parametrize("suffix,text,rows", [
    (".csv", "a,b\n1,2\n3,4\n", 2),
    (".tsv", "a\tb\n1\t2\n", 1),
    (".json", '[{"a":1},{"a":2}]', 2),
    (".jsonl", '{"a":1}\n{"a":2}\n', 2),
])
def test_all_structured_data_formats_parse(suffix, text, rows):
    source = {"source_id": 1, "ref": "data" + suffix, "sha256": "abc", "text": text}
    parsed = _parse_dataset(source)
    assert len(parsed) == rows


def test_strict_json_rejects_duplicate_keys_and_malformed_jsonl():
    with pytest.raises(ValueError, match="duplicate JSON key"):
        _json_records('{"a":1,"a":2}', ".json")
    with pytest.raises(ValueError, match="line 2"):
        _json_records('{"a":1}\n{bad}\n', ".jsonl")


def test_strict_csv_rejects_duplicate_headers_and_row_overflow():
    with pytest.raises(ValueError, match="duplicate CSV/TSV column"):
        _parse_dataset({"source_id": 1, "ref": "bad.csv", "sha256": "x", "text": "a,a\n1,2\n"})
    with pytest.raises(ValueError, match="more cells than the header"):
        _parse_dataset({"source_id": 1, "ref": "bad.csv", "sha256": "x", "text": "a,b\n1,2,3\n"})


def test_project_plan_contract_rejects_unknown_or_cyclic_dependencies():
    payload = {
        "title": "A project", "objectives": ["Ship"], "scope_in": ["Build"], "scope_out": [],
        "milestones": [
            {"id": "stage_a", "title": "A", "description": "A", "depends_on": ["stage_b"],
             "deliverables": ["A"], "acceptance_criteria": ["A complete"], "duration_assumption": "one week"},
            {"id": "stage_b", "title": "B", "description": "B", "depends_on": ["stage_a"],
             "deliverables": ["B"], "acceptance_criteria": ["B complete"], "duration_assumption": "one week"},
        ],
        "deliverables": ["A"], "risks": [{"risk": "R", "impact": "I", "mitigation": "M"}],
        "resource_assumptions": ["R"], "timeline_assumptions": ["T"], "acceptance_criteria": ["A"],
    }
    with pytest.raises(ValueError, match="cycle"):
        ProjectPlanDraft.model_validate(payload)

@pytest.mark.parametrize("family_request,filename,source_text", [
    ("Rewrite this text in a clearer style", "brief.md", "Amina Bello may deliver 12 reports by 30 June 2027 [1]."),
    ("Analyze this CSV dataset and summarize its descriptive statistics", "scores.csv", "name,score\nAda,10\nBen,14\n"),
    ("Create a project plan with milestones, dependencies and risks", "context.md", "The project is a community research launch."),
])
def test_v016_families_compile_approve_and_reuse_pinned_skills(tmp_path, family_request, filename, source_text):
    client, finished = _api_task(tmp_path, family_request, filename, source_text, blind_evaluator=IndependentBlindReviewer())
    task_id = finished["task_id"]
    created = client.post(f"/tasks/{task_id}/skill", json={"name": "Reusable family workflow"})
    assert created.status_code == 200, created.text
    skill = created.json()
    skill_id = skill["id"]
    family_id = skill["task_family"]
    steps = set(skill["steps"])
    assert family_id in {"content_transformation", "structured_data_analysis", "project_planning"}
    assert steps
    assert skill["capability_refs"]
    assert all(version for _, version in skill["capability_refs"])

    assert client.post(f"/skills/{skill_id}/negatives", json={"text": "Do an unrelated task outside this workflow"}).status_code == 200
    tested = client.post(f"/skills/{skill_id}/tests")
    assert tested.status_code == 202, tested.text
    skill = client.get(f"/skills/{skill_id}").json()
    assert skill["status"] == "REVIEW_REQUIRED", skill
    assert all(row["passed"] for row in skill["tests"]["results"]), skill["tests"]

    approved = client.post(f"/skills/{skill_id}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"

    invocation = client.post(f"/skills/{skill_id}/invoke", json={"text": family_request + " for a new input"})
    assert invocation.status_code == 200, invocation.text
    invoked_task = invocation.json()
    new_id = invoked_task["task_id"]
    confirmed = client.post(f"/tasks/{new_id}/confirm", json={"version": invoked_task["version"]})
    assert confirmed.status_code == 200, confirmed.text
    source = client.post(f"/tasks/{new_id}/context/files", json={"filename": filename, "text": source_text})
    assert source.status_code == 200, source.text
    finalized = client.post(f"/tasks/{new_id}/context/finalize", json={})
    assert finalized.status_code == 200, finalized.text
    run = client.post(f"/tasks/{new_id}/run", json={})
    assert run.status_code == 202, run.text
    reused = client.get(f"/tasks/{new_id}").json()
    assert reused["state"] == "FINALIZED"
    assert reused["skill"]["id"] == skill_id
    assert reused["skill"]["version"] == 1
    assert reused["plan"]["task_family"] == family_id
    assert {node["id"] for node in reused["plan"]["nodes"]} == steps

class RetryOnceProducer(V016Producer):
    def __init__(self):
        super().__init__()
        self.fail_transformation_once = True

    def ask(self, system, user, schema):
        if schema is TransformationDraft and self.fail_transformation_once:
            self.fail_transformation_once = False
            from probatum.kernel.llm import ModelError
            raise ModelError("HTTP 429")
        return super().ask(system, user, schema)


def test_strict_family_profile_requires_blind_evaluation(tmp_path):
    client, task = _api_task(tmp_path, "Perform a high confidence rewrite of this text", "brief.md",
                             "Amina Bello may deliver 12 reports by 30 June 2027 [1].")
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert task["plan"]["assurance_profile"] == "STRICT"
    assert "blind" in record["required_gates"]
    assert record["gate_results"]["blind"] == "UNKNOWN"
    assert record["final_status"] == "REVIEW_REQUIRED"
    assert any("blind evaluator" in item.lower() for item in record["limitations"])


def test_same_model_cannot_satisfy_transformation_semantic_assurance(tmp_path):
    producer = V016Producer()
    client, task = _api_task(tmp_path, "Rewrite this text in a clearer style", "brief.md",
                             "Amina Bello may deliver 12 reports by 30 June 2027 [1].",
                             producer=producer, evaluator=producer)
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["gate_results"]["semantic_fidelity"] == "UNKNOWN"
    assert record["evaluation"]["independence_level"] == "SAME_MODEL"
    assert record["final_status"] == "REVIEW_REQUIRED"


def test_transformation_recovers_after_bounded_provider_failure(tmp_path):
    producer = RetryOnceProducer()
    client, task = _api_task(tmp_path, "Rewrite this text in a clearer style", "brief.md",
                             "Amina Bello may deliver 12 reports by 30 June 2027 [1].", producer=producer)
    assert task["state"] == "PAUSED_RETRYABLE"
    assert task["plan"]["nodes"][0]["status"] == "FAILED_RETRYABLE"
    retried = client.post(f"/tasks/{task['task_id']}/run", json={})
    assert retried.status_code == 202, retried.text
    final = client.get(f"/tasks/{task['task_id']}").json()
    assert final["state"] == "FINALIZED"
    assert all(n["status"] == "SUCCEEDED" for n in final["plan"]["nodes"])
    record = next(a["content"] for a in final["artifacts"] if a["node_id"] == "assurance_record")
    assert record["retries"] == [{"node": "transform", "attempts": 2}]
    assert record["recovery"]
    assert record["execution_intelligence"]["dependency_recovery_history"]


def test_family_assurance_binds_source_and_every_family_artifact(tmp_path):
    for i, (request, filename, source) in enumerate([
        ("Rewrite this text in a clearer style", "brief.md", "Amina Bello may deliver 12 reports by 30 June 2027 [1]."),
        ("Analyze this CSV dataset and summarize its descriptive statistics", "scores.csv", "name,score\nAda,10\nBen,14\n"),
        ("Create a project plan with milestones, dependencies and risks", "context.md", "The project is a community research launch."),
    ]):
        client, task = _api_task(tmp_path, request, filename, source, blind_evaluator=IndependentBlindReviewer())
        record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
        task_artifacts = {a["artifact_id"]: a for a in task["artifacts"]}
        assert record["source_refs"][0]["sha256"]
        assert record["family_artifact_refs"]
        for ref in record["family_artifact_refs"]:
            assert ref["artifact_id"] in task_artifacts
            assert ref["sha256"] == task_artifacts[ref["artifact_id"]]["sha256"]
        assert record["execution_audit"]["status"] == "PASS"


def test_structured_profile_exposes_mixed_types_and_counts(tmp_path):
    _, task = _api_task(tmp_path, "Analyze this CSV dataset and summarize its descriptive statistics",
                        "mixed.csv", "value\n10\nunknown\n12\n \n")
    profile = next(a["content"] for a in task["artifacts"] if a["node_id"] == "profile")
    column = profile["profiles"][0]["columns"][0]
    assert column["type_counts"] == {"integer": 2, "string": 1}
    assert column["mixed_type"] is True
    assert column["missing"] == 1


def test_structured_analysis_discloses_unsupported_inferential_request(tmp_path):
    _, task = _api_task(tmp_path, "Analyze this CSV dataset and predict next month's scores",
                        "scores.csv", "name,score\nAda,10\nBen,14\n")
    record = next(a["content"] for a in task["artifacts"] if a["node_id"] == "assurance_record")
    assert record["gate_results"]["supported_scope"] == "UNKNOWN"
    assert "forecasting" in record["deliverable"]["markdown"].lower()
    assert record["final_status"] == "REVIEW_REQUIRED"


def test_structured_parser_enforces_row_column_cell_byte_and_depth_limits():
    from probatum.agents.v016 import MAX_DATA_BYTES, MAX_DATA_COLUMNS, MAX_DATA_ROWS, MAX_CELL_CHARS, MAX_JSON_DEPTH
    with pytest.raises(ValueError, match="bytes"):
        _parse_dataset({"source_id": 1, "ref": "x.csv", "sha256": "x", "text": "a\n" + "x" * MAX_DATA_BYTES})
    wide = ",".join(f"c{i}" for i in range(MAX_DATA_COLUMNS + 1)) + "\n"
    with pytest.raises(ValueError, match="columns"):
        _parse_dataset({"source_id": 1, "ref": "x.csv", "sha256": "x", "text": wide})
    huge_cell = "value\n" + ("x" * (MAX_CELL_CHARS + 1))
    with pytest.raises(ValueError, match="cell"):
        _parse_dataset({"source_id": 1, "ref": "x.csv", "sha256": "x", "text": huge_cell})
    too_many_rows = "value\n" + "1\n" * (MAX_DATA_ROWS + 1)
    with pytest.raises(ValueError, match="rows"):
        _parse_dataset({"source_id": 1, "ref": "x.csv", "sha256": "x", "text": too_many_rows})
    deep = '{"x":' * (MAX_JSON_DEPTH + 2) + "0" + "}" * (MAX_JSON_DEPTH + 2)
    with pytest.raises(ValueError, match="nesting"):
        _json_records(deep, ".json")
