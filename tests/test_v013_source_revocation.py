from __future__ import annotations

import hashlib
import json

import pytest

from probatum.auditors.execution import audit_execution, _snapshot_intact
from probatum.context.source_index import SourceRetriever
from probatum.context.manager import Context
from probatum.intent.intake import Intake
from probatum.orchestration.orchestrator import Orchestrator
from probatum.assurance.controller import Assurance
from tests.fakes import Evaluator, Producer, TEXT
from probatum.kernel.store import Store


def _add_source(store, task_id, kind, ref, text, metadata=None):
    digest = hashlib.sha256(text.encode()).hexdigest()
    store.add_source(task_id, kind, ref, digest, text, "user_provided", "OK", [], metadata or {})
    return next(s for s in store.sources(task_id) if s["ref"] == ref)


def test_revocation_redacts_recursively_copied_history_sources_and_vectors(tmp_path):
    store = Store(str(tmp_path / "revocation-chain.db"))
    for task_id in ("task-root", "task-middle", "task-leaf", "task-query"):
        store.create(task_id, task_id, "owner-a")
    text = "The approved architecture defines the execution boundary, review checkpoints and source provenance."
    root = _add_source(store, "task-root", "file", "architecture.md", text)
    middle = _add_source(store, "task-middle", "task_history_snapshot", "task-history:task-root/1/architecture.md", text,
                         {"source_provenance": {"source_library": "TASK_HISTORY", "source_task_id": "task-root",
                                                "source_task_source_id": root["source_id"]}})
    leaf = _add_source(store, "task-leaf", "task_history_snapshot", "task-history:task-middle/1/architecture.md", text,
                       {"source_provenance": {"source_library": "TASK_HISTORY", "source_task_id": "task-middle",
                                              "source_task_source_id": middle["source_id"]}})
    for task_id, source_id in (("task-root", root["source_id"]), ("task-middle", middle["source_id"]),
                               ("task-leaf", leaf["source_id"])):
        store.put_source_embedding(f"TASK:{task_id}:{source_id}", root["sha256"], "embed/test", [1.0, 0.0])
    result = store.revoke_task_source("task-root", root["source_id"], "owner-a", "Owner withdrew source.")
    assert result["revoked"] and not result["already_revoked"]
    assert result["derived_copy_count"] == 2
    assert set(result["affected_tasks"]) == {"task-middle", "task-leaf"}
    for task_id in ("task-root", "task-middle", "task-leaf"):
        source = store.sources(task_id, with_text=True)[0]
        assert source["extraction_status"] == "REVOKED"
        assert source["text"] == ""
        assert "source_revoked" in source["flags"]
        assert _snapshot_intact(source)
        assert not store.get_source_embedding(f"TASK:{task_id}:{source['source_id']}", root["sha256"], "embed/test")
    assert len(store.source_revocations_for_task("task-root")) == 1
    assert len(store.source_revocations_for_task("task-middle")) == 1
    assert len(store.source_revocations_for_task("task-leaf")) == 1
    repeated = store.revoke_task_source("task-root", root["source_id"], "owner-a", "retry")
    assert repeated["already_revoked"] is True
    found = SourceRetriever(store, "owner-a").search("task-query", "architecture execution boundary",
              include_task_sources=False, task_refs=["task-root", "task-middle", "task-leaf"])
    assert found["candidate_count"] == 0
    assert found["items"] == []


def test_revocation_is_owner_scoped_and_cannot_delete_another_users_source(tmp_path):
    store = Store(str(tmp_path / "revocation-owner.db"))
    store.create("private-task", "private", "owner-a")
    store.create("caller-task", "caller", "owner-b")
    source = _add_source(store, "private-task", "file", "private.txt", "Private information and decisions.")
    with pytest.raises(KeyError):
        store.revoke_task_source("private-task", source["source_id"], "owner-b", "not authorized")
    assert store.sources("private-task", with_text=True)[0]["text"] == "Private information and decisions."


def test_revoked_snapshot_audit_requires_valid_tombstone_metadata(tmp_path):
    valid = {"extraction_status": "REVOKED", "text": "", "sha256": "abc",
             "flags": ["source_revoked"], "metadata": {"source_revocation": {"original_sha256": "abc"}}}
    assert _snapshot_intact(valid)
    assert not _snapshot_intact({**valid, "text": "not redacted"})
    assert not _snapshot_intact({**valid, "metadata": {"source_revocation": {"original_sha256": "other"}}})


def test_project_source_revocation_redacts_task_snapshots_and_history_descendants(tmp_path):
    store = Store(str(tmp_path / "project-revocation-chain.db"))
    for task_id in ("project-copy", "history-copy", "query-task"):
        store.create(task_id, task_id, "owner-a")

    text = "The project brief defines the product scope, core user workflows and acceptance criteria."
    digest = hashlib.sha256(text.encode()).hexdigest()
    project_source = store.add_project_source(
        "ps-root", "owner-a", "project-alpha", "project_file", "brief.md", digest,
        text, "user_provided", "OK", [], {"version": "1"})

    project_snapshot = _add_source(
        store, "project-copy", "project_library", "project:project-alpha/ps-root/brief.md", text,
        {"source_provenance": {"source_library": "PROJECT", "project_ref": "project-alpha",
                               "project_source_id": "ps-root", "source_sha256": digest}})
    history_snapshot = _add_source(
        store, "history-copy", "task_history_snapshot", "task-history:project-copy/1/brief.md", text,
        {"source_provenance": {"source_library": "TASK_HISTORY", "source_task_id": "project-copy",
                               "source_task_source_id": project_snapshot["source_id"],
                               "authorization": "explicit_user_selected_task_ref"}})

    for task_id, source_id in (("project-copy", project_snapshot["source_id"]),
                               ("history-copy", history_snapshot["source_id"])):
        store.put_source_embedding(f"TASK:{task_id}:{source_id}", digest, "embed/test", [1.0, 0.0])
    store.put_source_embedding("PROJECT:ps-root", digest, "embed/test", [1.0, 0.0])

    result = store.revoke_project_source("ps-root", "owner-a", "Project brief withdrawn by owner.")
    assert result["revoked"] and not result["already_revoked"]
    assert result["derived_copy_count"] == 2
    assert set(result["affected_tasks"]) == {"project-copy", "history-copy"}

    root_after = store.project_source("ps-root", "owner-a")
    assert root_after["text"] == ""
    assert root_after["extraction_status"] == "REVOKED"
    assert "source_revoked" in root_after["flags"]

    for task_id in ("project-copy", "history-copy"):
        source = store.sources(task_id, with_text=True)[0]
        assert source["text"] == ""
        assert source["extraction_status"] == "REVOKED"
        assert "source_revoked" in source["flags"]
        assert _snapshot_intact(source)
        assert len(store.source_revocations_for_task(task_id)) == 1
        assert not store.get_source_embedding(
            f"TASK:{task_id}:{source['source_id']}", digest, "embed/test")

    assert not store.get_source_embedding("PROJECT:ps-root", digest, "embed/test")
    assert SourceRetriever(store, "owner-a").search(
        "query-task", "project brief product scope", include_task_sources=False,
        project_ref="project-alpha")["items"] == []
    assert SourceRetriever(store, "owner-a").search(
        "query-task", "project brief product scope", include_task_sources=False,
        task_refs=["project-copy", "history-copy"])["items"] == []

    repeated = store.revoke_project_source("ps-root", "owner-a", "idempotent retry")
    assert repeated["revoked"] and repeated["already_revoked"]


def test_project_source_revocation_is_owner_scoped(tmp_path):
    store = Store(str(tmp_path / "project-revocation-owner.db"))
    text = "Owner A project source with private scope and decisions."
    digest = hashlib.sha256(text.encode()).hexdigest()
    store.add_project_source("ps-private", "owner-a", "project-private", "project_file", "private.md",
                             digest, text, "user_provided", "OK", [], {})
    with pytest.raises(KeyError):
        store.revoke_project_source("ps-private", "owner-b", "not authorized")
    assert store.project_source("ps-private", "owner-a")["text"] == text


def test_project_source_delete_api_returns_recursive_revocation_receipt(tmp_path):
    from fastapi.testclient import TestClient
    from probatum.api.app import create_app
    from tests.fakes import Producer

    token = "v013-project-revoke-token"
    client = TestClient(create_app(model=Producer(), db=str(tmp_path / "project-revocation-api.db"),
                                   token=token, inline_jobs=True),
                        headers={"Authorization": "Bearer " + token})
    content = "The project requirements define scope limits and delivery criteria."
    saved = client.post("/projects/project-1/sources", json={"filename": "requirements.md", "text": content})
    assert saved.status_code == 200, saved.text
    source_id = saved.json()["id"]

    deleted = client.request("DELETE", f"/projects/project-1/sources/{source_id}",
                             json={"reason": "The project owner withdrew this source."})
    assert deleted.status_code == 200, deleted.text
    payload = deleted.json()
    assert payload["deleted"] is True
    assert payload["revoked"] is True
    assert payload["source_id"] == source_id
    assert payload["derived_copy_count"] == 0

    listed = client.get("/projects/project-1/sources")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["extraction_status"] == "REVOKED"
    assert "text" not in listed.json()["items"][0]


def test_source_revocation_is_visible_to_execution_auditor(tmp_path):
    store = Store(str(tmp_path / "revocation-audit.db"))
    store.create("task-a", "task with source", "owner-a")
    source = _add_source(store, "task-a", "file", "brief.md", "The approved project scope and deliverables.")
    store.revoke_task_source("task-a", source["source_id"], "owner-a", "Withdrawn by source owner.")
    audit = audit_execution({"task_id": "task-a", "plan": {"nodes": []}}, store)
    check = next(c for c in audit["checks"] if c["check_id"] == "source_revocation_awareness")
    assert check["status"] == "UNKNOWN"
    assert "not automatically regenerated" in check["detail"]


def test_revoked_source_prevents_old_task_from_being_reported_verified_complete(tmp_path):
    store = Store(str(tmp_path / "revoked-final-outcome.db"))
    model = Producer()
    intake = Intake(store, model)
    task_id = intake.receive("Compare the project options using the supplied source.", "owner-a")
    draft = intake.draft(task_id)
    intake.confirm(task_id, draft["version"])
    context = Context(store, None)
    context.add_file(task_id, "brief.txt", TEXT)
    context.finalize(task_id)
    assembled = Orchestrator(store, model).run(task_id)
    assert assembled["state"] == "ASSEMBLED"
    source = store.sources(task_id, with_text=True)[0]
    store.revoke_task_source(task_id, source["source_id"], "owner-a", "Source owner withdrew this document.")

    final = Assurance(store, model, Evaluator()).run(task_id)
    assert final["state"] == "FINALIZED"
    assert final["outcome"] == "REVIEW_REQUIRED"
    record = next(a for a in store.artifacts(task_id) if a["node_id"] == "assurance_record")
    import json
    assurance_record = json.loads(record["content"])
    assert assurance_record["execution_audit"]["status"] == "UNKNOWN"
    assert any("source revocation event" in item for item in assurance_record["limitations"])
