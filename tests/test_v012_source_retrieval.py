from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from probatum.api.app import create_app
from probatum.context.source_index import SourceRetriever
from probatum.kernel.store import StorageLimitExceeded, Store
from tests.fakes import Producer

TOKEN = "v012-source-index-token"
HEADERS = {"Authorization": "Bearer " + TOKEN}


class FakeEmbeddings:
    identity = "test-embeddings/v1"

    def embed(self, texts):
        out = []
        for text in texts:
            value = text.lower()
            if any(word in value for word in ("scope", "boundary", "charter", "deliverable")):
                out.append([1.0, 0.0, 0.0])
            elif any(word in value for word in ("budget", "cost", "price", "fee")):
                out.append([0.0, 1.0, 0.0])
            else:
                out.append([0.0, 0.0, 1.0])
        return out


def test_semantic_source_retrieval_can_find_conceptual_match_without_shared_terms(tmp_path):
    store = Store(str(tmp_path / "semantic-sources.db"))
    store.create("task-source", "find project scope", "owner-a")
    text = "The charter defines boundaries, exclusions, and deliverables for the work."
    store.add_source("task-source", "file", "charter.md", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    retriever = SourceRetriever(store, "owner-a", FakeEmbeddings())
    result = retriever.search("task-source", "what are the scope limits?", limit=5)
    assert result["retrieval_method"] == "HYBRID_SOURCE_EMBEDDING_BM25"
    assert result["items"][0]["ref"] == "charter.md"
    assert result["items"][0]["semantic_similarity"] > 0.9
    assert store.get_source_embedding("TASK:task-source:1", hashlib.sha256(text.encode()).hexdigest(), FakeEmbeddings.identity)
    assert "does not establish" in result["limitations"][-1]


def test_source_retrieval_falls_back_explicitly_when_embedding_provider_fails(tmp_path):
    class Broken:
        identity = "broken/provider"
        def embed(self, texts):
            raise RuntimeError("provider unavailable")
    store = Store(str(tmp_path / "fallback.db"))
    store.create("task-fallback", "find budget", "owner-a")
    text = "The approved project budget is 500 dollars."
    store.add_source("task-fallback", "file", "budget.txt", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    result = SourceRetriever(store, "owner-a", Broken()).search("task-fallback", "project budget", limit=3)
    assert result["retrieval_method"] == "BM25_LEXICAL_FALLBACK"
    assert result["items"][0]["ref"] == "budget.txt"
    assert any("RuntimeError" in x for x in result["limitations"])


def test_project_source_library_is_owner_scoped_and_metadata_only_by_default(tmp_path):
    store = Store(str(tmp_path / "project-scope.db"))
    content = "Project scope, dependencies and acceptance boundaries."
    digest = hashlib.sha256(content.encode()).hexdigest()
    store.add_project_source("ps_a", "owner-a", "project-1", "project_file", "charter.md", digest,
                             content, "user_provided", "OK", [], {"version": "1"})
    store.add_project_source("ps_b", "owner-b", "project-1", "project_file", "charter.md", digest,
                             content, "user_provided", "OK", [], {"version": "1"})
    assert store.project_sources("owner-a", "project-1")[0]["text"] == ""
    assert store.project_sources("owner-a", "project-1", include_text=True)[0]["text"] == content
    assert len(store.project_sources("owner-b", "project-1")) == 1
    assert store.delete_project_source("ps_a", "owner-a") is True
    # Deletion is represented by a provenance-preserving tombstone rather than
    # physically removing the row. Its content is redacted and no longer retrievable.
    revoked = store.project_sources("owner-a", "project-1")[0]
    assert revoked["id"] == "ps_a" and revoked["extraction_status"] == "REVOKED"
    assert revoked["text"] == "" and "source_revoked" in revoked["flags"]
    assert len(store.project_sources("owner-b", "project-1")) == 1


def test_project_source_retrieval_imports_immutable_snapshot_into_task(tmp_path):
    app = create_app(model=Producer(), db=str(tmp_path / "project-import.db"), token=TOKEN, inline_jobs=True)
    client = TestClient(app, headers=HEADERS)
    draft = client.post("/tasks", json={"text": "Use the project charter to define the scope of this comparison."}).json()
    task_id = draft["task_id"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": draft["version"]})
    saved = client.post("/projects/project-123/sources", json={
        "filename": "charter.md", "text": "The charter establishes project boundaries, exclusions and deliverables."})
    assert saved.status_code == 200, saved.text
    assert "text" not in saved.json()
    search = client.post(f"/tasks/{task_id}/context/retrieve", json={
        "query": "project scope boundaries and deliverables", "project_ref": "project-123",
        "include_task_sources": False, "limit": 5})
    assert search.status_code == 200, search.text
    body = search.json()
    assert body["items"]
    assert body["items"][0]["source_scope"] == "PROJECT"
    assert body["import"]["imported"][0]["added"] is True
    discovered = client.get("/projects")
    assert discovered.status_code == 200, discovered.text
    assert discovered.json()["items"][0]["project_ref"] == "project-123"
    task = client.get(f"/tasks/{task_id}").json()
    project_source = next(s for s in task["sources"] if s["kind"] == "project_library")
    assert project_source["metadata"]["source_provenance"]["project_ref"] == "project-123"
    assert project_source["metadata"]["source_provenance"]["source_sha256"] == project_source["sha256"]


def test_project_scope_reference_is_validated_and_task_sources_are_owner_checked(tmp_path):
    store = Store(str(tmp_path / "invalid-scope.db"))
    store.create("task-x", "x", "owner-x")
    with pytest.raises(ValueError):
        SourceRetriever(store, "owner-x").search("task-x", "scope", include_task_sources=False, project_ref="../other")
    with pytest.raises(KeyError):
        SourceRetriever(store, "owner-y").search("task-x", "scope", include_task_sources=True)


def test_zero_relevance_sources_are_not_imported(tmp_path):
    store = Store(str(tmp_path / "zero-relevance.db"))
    store.create("task-zero", "find something", "owner-a")
    text = "A document about tropical bird migration and nesting patterns."
    store.add_source("task-zero", "file", "birds.txt", hashlib.sha256(text.encode()).hexdigest(),
                     text, "user_provided", "OK", [])
    result = SourceRetriever(store, "owner-a").search("task-zero", "invoice payment schedule", limit=5)
    assert result["items"] == []
    assert any("No candidate source" in item for item in result["limitations"])


def test_project_only_retrieval_still_requires_task_ownership(tmp_path):
    store = Store(str(tmp_path / "project-only-owner.db"))
    store.create("task-owned", "task", "owner-a")
    with pytest.raises(KeyError):
        SourceRetriever(store, "owner-b").search("task-owned", "anything", include_task_sources=False,
                                                     project_ref="project-1")


def test_project_library_has_per_project_storage_limits_and_deduplicates_first(tmp_path, monkeypatch):
    import probatum.kernel.store as store_module
    monkeypatch.setattr(store_module, "MAX_PROJECT_SOURCE_COUNT", 1)
    store = Store(str(tmp_path / "project-quota.db"))
    one = "First project document."
    digest_one = hashlib.sha256(one.encode()).hexdigest()
    first = store.add_project_source("ps-one", "owner-a", "project-1", "project_file", "one.txt",
                                     digest_one, one, "user_provided", "OK", [], {})
    duplicate = store.add_project_source("ps-two", "owner-a", "project-1", "project_file", "renamed.txt",
                                         digest_one, one, "user_provided", "OK", [], {})
    assert first["id"] == duplicate["id"]
    two = "Second distinct project document."
    with pytest.raises(StorageLimitExceeded):
        store.add_project_source("ps-three", "owner-a", "project-1", "project_file", "two.txt",
                                 hashlib.sha256(two.encode()).hexdigest(), two, "user_provided", "OK", [], {})
    # The quota is namespaced by owner and project.
    assert store.add_project_source("ps-four", "owner-b", "project-1", "project_file", "two.txt",
                                    hashlib.sha256(two.encode()).hexdigest(), two, "user_provided", "OK", [], {})["owner_id"] == "owner-b"


def test_project_library_discovery_is_owner_scoped_and_hides_source_text(tmp_path):
    store = Store(str(tmp_path / "project-discovery.db"))
    for owner, ref, text in (("owner-a", "alpha", "Alpha project notes."),
                             ("owner-a", "beta", "Beta project notes."),
                             ("owner-b", "private", "Private project notes.")):
        store.add_project_source("ps-" + ref, owner, ref, "project_file", ref + ".txt",
            hashlib.sha256(text.encode()).hexdigest(), text, "user_provided", "OK", [], {})
    items = store.list_project_libraries("owner-a")
    assert [item["project_ref"] for item in items] == ["alpha", "beta"]
    assert all(item["usable_source_count"] == 1 for item in items)
    assert all("text" not in item for item in items)
    assert store.list_project_libraries("owner-b")[0]["project_ref"] == "private"


def test_project_library_discovery_includes_only_active_shared_access(tmp_path):
    store = Store(str(tmp_path / "project-shared-discovery.db"))
    store.create_user("project-owner", "owner@example.test", "salt-a", "hash-a")
    store.create_user("project-member", "member@example.test", "salt-b", "hash-b")
    store.create_user("unrelated-user", "other@example.test", "salt-c", "hash-c")
    shared_text = "Shared product requirements and decision criteria."
    private_text = "Owner private project notes."
    store.add_project_source("ps-shared", "project-owner", "shared-roadmap", "project_file", "requirements.txt",
        hashlib.sha256(shared_text.encode()).hexdigest(), shared_text, "user_provided", "OK", [], {})
    store.add_project_source("ps-private", "project-owner", "private-roadmap", "project_file", "notes.txt",
        hashlib.sha256(private_text.encode()).hexdigest(), private_text, "user_provided", "OK", [], {})
    store.add_tenant_member("tenant:project-owner", "project-owner", "member@example.test", "MEMBER")
    store.grant_project_membership("project-owner", "project-owner", "shared-roadmap", "member@example.test", "VIEWER")
    assert [x["project_ref"] for x in store.list_project_libraries("project-member")] == ["shared-roadmap"]
    assert store.list_project_libraries("unrelated-user") == []
