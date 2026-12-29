"""v0.17 contract use through real task, assurance and artifact paths."""
from __future__ import annotations

import pytest

from probatum.kernel.store import Store
from tests.test_v016_task_families import (
    _api_task, IndependentBlindReviewer, IndependentReviewer, V016Producer,
)


@pytest.mark.parametrize("user_request,filename,body,expected_family", [
    ("Rewrite this text in a clearer style", "brief.md",
     "Amina Bello may deliver 12 reports by 30 June 2027 [1].", "content_transformation"),
    ("Analyze this CSV dataset and summarize its descriptive statistics", "scores.csv",
     "name,score\nAda,10\nBen,14\n", "structured_data_analysis"),
    ("Create a project plan with milestones, dependencies and risks", "context.md",
     "The project is a community research launch.", "project_planning"),
])
def test_canonical_contracts_persist_through_real_v016_family_lifecycle(
        tmp_path, user_request, filename, body, expected_family):
    client, finished = _api_task(tmp_path, user_request, filename, body,
        producer=V016Producer(), evaluator=IndependentReviewer(),
        blind_evaluator=IndependentBlindReviewer())
    assert finished["state"] == "FINALIZED"
    task_id = finished["task_id"]
    db_path = str(tmp_path / (filename.replace('.', '_') + ".db"))
    store = Store(db_path)

    task = store.get_task(task_id)
    assert task.manifest is not None
    assert task.context_requirement_set is not None
    assert task.context_packet is not None
    assert task.spec is not None and task.spec.task_family == expected_family
    assert task.plan is not None and task.plan.task_family == expected_family
    assert task.assurance_record is not None and task.oar is not None
    assert task.oar.final_status == finished["outcome"]

    results = store.node_execution_results(task_id)
    assert results and all(row.status == "SUCCEEDED" for row in results)
    assert store.check_results(task_id)
    assert all(row.subject_artifact_id is not None and row.subject_hash for row in store.check_results(task_id))

    artifacts = store.artifact_records(task_id, latest_only=False)
    assert artifacts
    family_nodes = {node.id: node for node in task.plan.nodes}
    for node_result in results:
        assert node_result.capability_id == family_nodes[node_result.node_id].capability_id
        assert node_result.capability_version == family_nodes[node_result.node_id].capability_version
        assert node_result.output_artifact_id is not None
        assert node_result.output_sha256
    assert store.verify_event_chain(task_id)["status"] == "PASS"
