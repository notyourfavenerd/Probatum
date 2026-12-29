from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.context.embeddings import EmbeddingError, OpenAICompatibleEmbeddings, cosine_similarity
from probatum.context.memory import ConflictAssessment, MemoryManager
from probatum.kernel.store import Store
from tests.fakes import Evaluator, Producer

TOKEN = "m" * 24
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeEmbedder:
    identity = "test-embeddings/v1"

    def embed(self, texts):
        vectors = []
        for text in texts:
            value = text.lower()
            # Test-only semantic mapping: the user-facing concept can differ lexically.
            if any(x in value for x in ("car", "vehicle", "automobile", "transport")):
                vectors.append([1.0, 0.0, 0.0, 0.0])
            elif any(x in value for x in ("garden", "plant", "flower", "horticulture")):
                vectors.append([0.0, 1.0, 0.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0, 0.0])
        return vectors


class BrokenEmbedder:
    identity = "broken-embeddings/v1"

    def embed(self, texts):
        raise EmbeddingError("offline")


class ContradictionModel:
    identity = "test-review/model"

    def ask(self, system, user, schema):
        assert schema is ConflictAssessment
        assert "NEW MEMORY" in user and "EXISTING MEMORY" in user
        return schema.model_validate({"relation": "CONTRADICTS", "rationale": "The two records specify incompatible preferences."})


def test_openai_compatible_embeddings_from_env_and_validation(monkeypatch):
    monkeypatch.setenv("PROBATUM_EMBEDDING_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("PROBATUM_EMBEDDING_API_KEY", "secret")
    monkeypatch.setenv("PROBATUM_EMBEDDING_MODEL", "embed-model")
    monkeypatch.setenv("PROBATUM_EMBEDDING_DIMENSIONS", "4")
    provider = OpenAICompatibleEmbeddings.from_env()
    assert provider.identity == "example.test/embed-model"
    assert cosine_similarity([1, 0, 0], [1, 0, 0]) == pytest.approx(1.0)
    assert cosine_similarity([1, 0], [1]) == 0.0


def test_semantic_memory_search_finds_conceptual_match_and_records_embedding(tmp_path):
    store = Store(str(tmp_path / "semantic-memory.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    created = manager.create("Vehicle preference", "Prefers compact cars for city driving.", tags=["transport"])
    assert created["embedding_status"] == "STORED"
    result = manager.search("automobile", limit=5)
    assert result["retrieval_method"] == "HYBRID_EMBEDDING_BM25"
    assert result["items"][0]["id"] == created["id"]
    assert result["items"][0]["semantic_similarity"] == pytest.approx(1.0)
    assert result["items"][0]["retrieval_method"] == "HYBRID_EMBEDDING_BM25"
    assert store.get_memory_embedding(created["id"], 1, FakeEmbedder.identity, created["content_sha256"]) is not None


def test_embedding_outage_explicitly_falls_back_to_lexical(tmp_path):
    store = Store(str(tmp_path / "fallback.db"))
    manager = MemoryManager(store, "user-a", BrokenEmbedder())
    manager.create("Editorial preference", "Use concise plain-language explanations.")
    result = manager.search("plain-language explanations")
    assert result["retrieval_method"] == "BM25_LEXICAL_FALLBACK"
    assert result["items"]
    assert any("fell back" in x for x in result["limitations"])


def test_scope_isolation_and_retrieval_metadata(tmp_path):
    store = Store(str(tmp_path / "scope.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    manager.create("Project transport decision", "Use compact vehicles.", scope="PROJECT", scope_ref="project-1")
    manager.create("Garden note", "Plant native flowers.", scope="PROJECT", scope_ref="project-2")
    result = manager.search("automobile", scopes=("PROJECT",), scope_refs={"PROJECT": "project-1"})
    assert len(result["items"]) == 1
    assert result["items"][0]["scope_ref"] == "project-1"
    assert manager.search("flowers", scopes=("PROJECT",), scope_refs={"PROJECT": "project-1"})["items"] == []


def test_freshness_ttl_marks_memory_stale_and_excludes_from_search(tmp_path):
    store = Store(str(tmp_path / "freshness.db"))
    manager = MemoryManager(store, "user-a")
    item = manager.create("Current editor preference", "Prefers compact answers.", freshness_ttl_days=1)
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE memories SET last_verified_at=? WHERE id=?", (old, item["id"]))
    result = manager.search("compact answers")
    assert result["items"] == []
    assert manager.get(item["id"])["status"] == "STALE"
    assert manager.list(include_stale=True)[0]["status"] == "STALE"


def test_memory_content_edit_updates_provenance_and_versioned_embedding(tmp_path):
    store = Store(str(tmp_path / "edit.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    item = manager.create("Vehicle preference", "Prefers compact cars.")
    updated = manager.update(item["id"], content="Prefers electric vehicles.")
    assert updated["version"] == 2
    assert updated["provenance"]["content_sha256"] == updated["content_sha256"]
    assert store.get_memory_embedding(item["id"], 2, FakeEmbedder.identity, updated["content_sha256"]) is not None
    # Only the current content version remains in the searchable derived index.
    assert store.get_memory_embedding(item["id"], 1, FakeEmbedder.identity, item["content_sha256"]) is None


def test_same_label_creates_potential_not_confirmed_conflict_without_model(tmp_path):
    store = Store(str(tmp_path / "potential-conflict.db"))
    manager = MemoryManager(store, "user-a")
    manager.create("Preferred writing tone", "Use detailed explanations.")
    new = manager.create("Preferred writing tone", "Use concise explanations.")
    assert len(new["conflict_candidates"]) == 1
    assert new["conflict_candidates"][0]["status"] == "POTENTIAL"
    assert new["conflict_candidates"][0]["relation"] == "SIMILARITY_CANDIDATE"
    assert "not proof" in new["conflict_candidates"][0]["rationale"]


def test_optional_model_can_confirm_conflict_and_user_can_resolve(tmp_path):
    store = Store(str(tmp_path / "confirmed-conflict.db"))
    manager = MemoryManager(store, "user-a", conflict_model=ContradictionModel())
    old = manager.create("Preferred writing tone", "Use detailed explanations.")
    new = manager.create("Preferred writing tone", "Use concise explanations.")
    conflict = new["conflict_candidates"][0]
    assert conflict["status"] == "CONFIRMED_CONFLICT"
    assert conflict["model_identity"] == ContradictionModel.identity
    listed = manager.conflicts()
    assert len(listed) == 1 and listed[0]["new_memory"]["id"] == new["id"]
    resolved = manager.resolve_conflict(conflict["id"], "KEEP_NEW")
    assert resolved["status"] == "RESOLVED_KEEP_NEW"
    assert manager.get(old["id"])["status"] == "SUPERSEDED"
    assert manager.get(new["id"])["status"] == "ACTIVE"
    assert manager.conflicts() == []


def test_memory_delete_removes_embeddings_and_conflict_projection(tmp_path):
    store = Store(str(tmp_path / "delete.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    old = manager.create("Vehicle preference", "Compact cars.")
    new = manager.create("Vehicle preference", "Small automobiles.")
    assert new["conflict_candidates"]
    manager.delete(new["id"])
    assert store.get_memory_embedding(new["id"], 1, FakeEmbedder.identity, new["content_sha256"]) is None
    assert manager.conflicts() == []
    assert manager.get(old["id"])["status"] == "ACTIVE"


def test_memory_api_exposes_search_and_conflict_resolution(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "api-memory.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/memory", json={"label": "Writing preference", "content": "Use clear concise explanations.",
                                             "freshness_ttl_days": 90})
    assert created.status_code == 200, created.text
    memory_id = created.json()["id"]
    searched = client.post("/memory/search", json={"query": "concise explanations"})
    assert searched.status_code == 200
    assert searched.json()["retrieval_method"] == "BM25_LEXICAL_FALLBACK"
    assert searched.json()["items"][0]["id"] == memory_id
    capabilities = client.get("/memory/capabilities").json()
    assert capabilities["configured_retrieval_method"] == "BM25_LEXICAL_FALLBACK"
    assert capabilities["embedding_configured"] is False
    assert capabilities["provider_health"] == "NOT_CHECKED"


def test_memory_provenance_records_source_hash_as_unverified(tmp_path):
    store = Store(str(tmp_path / "provenance.db"))
    manager = MemoryManager(store, "user-a")
    item = manager.create("Project fact", "The project uses Python.", source_hash="a" * 64)
    assert item["provenance"]["source_hash_provided"] is True
    assert item["provenance"]["source_hash_verified"] is False
    assert item["provenance"]["content_sha256"] == item["content_sha256"]


def test_old_memory_schema_migrates_without_losing_records(tmp_path):
    path = str(tmp_path / "old-memory.db")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE memories(id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, scope TEXT NOT NULL, label TEXT NOT NULL, content TEXT NOT NULL, tags TEXT NOT NULL, status TEXT NOT NULL, source_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_verified_at TEXT, expires_at TEXT, version INTEGER NOT NULL DEFAULT 1)")
        db.execute("INSERT INTO memories(id,owner_id,scope,label,content,tags,status,created_at,updated_at,last_verified_at,version) VALUES('m-old','u','USER','Old memory','keep this','[]','ACTIVE','now','now','now',1)")
    store = Store(path)
    item = store.get_memory("m-old", "u")
    assert item["content"] == "keep this"
    assert item["provenance"] == {}
    assert item["freshness_ttl_days"] is None
    with sqlite3.connect(path) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"memory_embeddings", "memory_conflicts"} <= tables


def test_api_conflict_candidate_can_be_reviewed_and_resolved_atomically(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "api-conflicts.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    first = client.post("/memory", json={"label": "Writing preference", "content": "Use detailed explanations."})
    second = client.post("/memory", json={"label": "Writing preference", "content": "Use concise explanations."})
    assert first.status_code == second.status_code == 200
    conflicts = client.get("/memory/conflicts")
    assert conflicts.status_code == 200
    assert len(conflicts.json()["items"]) == 1
    conflict = conflicts.json()["items"][0]
    resolved = client.post(f"/memory/conflicts/{conflict['id']}/resolve", json={"resolution": "KEEP_NEW"})
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "RESOLVED_KEEP_NEW"
    assert client.get(f"/memory/{first.json()['id']}").json()["status"] == "SUPERSEDED"
    assert client.get(f"/memory/{second.json()['id']}").json()["status"] == "ACTIVE"


def test_invalid_source_hash_is_rejected(tmp_path):
    manager = MemoryManager(Store(str(tmp_path / "invalid-hash.db")), "user-a")
    with pytest.raises(ValueError, match="SHA-256"):
        manager.create("Project fact", "Some fact", source_hash="not-a-hash")


def test_conflict_resolution_is_single_use(tmp_path):
    store = Store(str(tmp_path / "one-use-conflict.db"))
    manager = MemoryManager(store, "user-a")
    manager.create("Preferred tone", "Detailed output.")
    new = manager.create("Preferred tone", "Concise output.")
    conflict_id = new["conflict_candidates"][0]["id"]
    manager.resolve_conflict(conflict_id, "KEEP_BOTH")
    from probatum.kernel.store import Conflict
    with pytest.raises(Conflict, match="already been resolved"):
        manager.resolve_conflict(conflict_id, "KEEP_NEW")


def test_context_opt_in_memory_snapshot_preserves_memory_version_provenance(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "context-memory.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    remembered = client.post("/memory", json={"label": "Research report preference",
        "content": "For research reports, use concise prose and cite every material claim."}).json()
    created = client.post("/tasks", json={"text": "Compare the supplied tools and prepare a concise evidence-backed report."}).json()
    task_id = created["task_id"]
    assert client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]}).status_code == 200
    client.post(f"/tasks/{task_id}/context/files", json={"filename": "facts.txt", "text": "Tool A costs $8 per user per month."})
    finalized = client.post(f"/tasks/{task_id}/context/finalize", json={"include_memory": True, "memory_scopes": ["USER"]}).json()
    manifest = finalized["manifest"]
    memory_item = next(x for x in manifest["items"] if x["kind"] == "memory")
    provenance = memory_item["metadata"]["memory_provenance"]
    assert provenance["memory_id"] == remembered["id"]
    assert provenance["memory_version"] == remembered["version"]
    assert provenance["content_sha256"] == remembered["content_sha256"]
    assert manifest["memory_retrieval"]["included"] is True
    assert manifest["memory_retrieval"]["items"][0]["ref"] == memory_item["ref"]


def test_context_manifest_exposes_criterion_coverage_without_claiming_truth(tmp_path):
    app = create_app(model=Producer(), evaluator=Evaluator(), db=str(tmp_path / "coverage.db"), token=TOKEN)
    client = TestClient(app, headers=HEADERS)
    created = client.post("/tasks", json={"text": "Compare supplied tools using costs evidence."}).json()
    task_id = created["task_id"]
    client.post(f"/tasks/{task_id}/confirm", json={"version": created["version"]})
    client.post(f"/tasks/{task_id}/context/files", json={"filename": "costs.txt", "text": "Tool A costs $8 per user per month."})
    manifest = client.post(f"/tasks/{task_id}/context/finalize").json()["manifest"]
    coverage = manifest["context_sufficiency"]
    assert coverage["mandatory_criteria"] == 1
    assert coverage["criteria"][0]["lexical_candidate_status"] == "CANDIDATES_FOUND"
    assert "does not establish factual truth" in coverage["disclaimer"]


def test_conflict_records_are_version_pinned_and_old_review_cannot_overwrite_edits(tmp_path):
    store = Store(str(tmp_path / "versioned-conflicts.db"))
    manager = MemoryManager(store, "user-a")
    baseline = manager.create("Writing preference", "Use detailed prose.")
    current = manager.create("Writing preference", "Use concise prose.")
    old_conflict = current["conflict_candidates"][0]
    manager.update(current["id"], content="Use plain-language concise prose.")
    latest_conflicts = manager.conflicts()
    assert len(latest_conflicts) == 1
    latest = latest_conflicts[0]
    assert latest["new_memory_version"] == 2
    assert latest["new_memory"]["content"] == "Use plain-language concise prose."
    assert old_conflict["new_memory_version"] == 1
    archived_old = store.get_memory_conflict(old_conflict["id"], "user-a")
    assert archived_old["status"] == "INVALIDATED_MEMORY_CHANGED"
    from probatum.kernel.store import Conflict
    with pytest.raises(Conflict, match="already been resolved"):
        manager.resolve_conflict(old_conflict["id"], "KEEP_NEW")
    resolved = manager.resolve_conflict(latest["id"], "KEEP_NEW")
    assert resolved["status"] == "RESOLVED_KEEP_NEW"
    assert manager.get(baseline["id"])["status"] == "SUPERSEDED"


def test_stale_or_superseded_memories_purge_derived_embeddings(tmp_path):
    store = Store(str(tmp_path / "inactive-vectors.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    item = manager.create("Transport preference", "Prefers compact cars.")
    assert store.get_memory_embedding(item["id"], 1, FakeEmbedder.identity, item["content_sha256"]) is not None
    stale = manager.update(item["id"], status="STALE")
    assert stale["status"] == "STALE"
    assert store.get_memory_embedding(item["id"], 1, FakeEmbedder.identity, item["content_sha256"]) is None


def test_conflict_resolution_purges_vectors_for_superseded_record(tmp_path):
    store = Store(str(tmp_path / "conflict-vectors.db"))
    manager = MemoryManager(store, "user-a", FakeEmbedder())
    old = manager.create("Preferred response style", "Use detailed explanations.")
    new = manager.create("Preferred response style", "Use concise explanations.")
    assert store.get_memory_embedding(old["id"], 1, FakeEmbedder.identity, old["content_sha256"]) is not None
    conflict_id = new["conflict_candidates"][0]["id"]
    manager.resolve_conflict(conflict_id, "KEEP_NEW")
    assert store.get_memory_embedding(old["id"], 1, FakeEmbedder.identity, old["content_sha256"]) is None
    assert store.get_memory_embedding(new["id"], 1, FakeEmbedder.identity, new["content_sha256"]) is not None


def test_embedding_dimensions_env_must_be_integer(monkeypatch):
    monkeypatch.setenv("PROBATUM_EMBEDDING_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("PROBATUM_EMBEDDING_API_KEY", "secret")
    monkeypatch.setenv("PROBATUM_EMBEDDING_MODEL", "embed-model")
    monkeypatch.setenv("PROBATUM_EMBEDDING_DIMENSIONS", "many")
    with pytest.raises(EmbeddingError, match="must be an integer"):
        OpenAICompatibleEmbeddings.from_env()


def test_embedding_adapter_rejects_nonlocal_plain_http():
    with pytest.raises(EmbeddingError, match="must use HTTPS"):
        OpenAICompatibleEmbeddings("http://remote.example/v1", "secret", "embed-model")


def test_embedding_adapter_rejects_duplicate_or_missing_response_indices(monkeypatch):
    import io
    import json
    import probatum.context.embeddings as embedding_module

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()

    malformed = {"data": [
        {"index": 0, "embedding": [1.0] * 8},
        {"index": 0, "embedding": [0.0] * 8},
    ]}
    monkeypatch.setattr(embedding_module, "open_no_redirect", lambda *args, **kwargs: FakeResponse(json.dumps(malformed).encode()))
    provider = OpenAICompatibleEmbeddings("https://example.test/v1", "secret", "embed-model")
    with pytest.raises(EmbeddingError, match="count or indices"):
        provider.embed(["first", "second"])


def test_openai_compatible_embedding_adapter_sends_inputs_and_parses_indexed_vectors(monkeypatch):
    import io
    import json
    import probatum.context.embeddings as embedding_module

    observed = {}

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.close()

    payload = {"data": [
        {"index": 1, "embedding": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
        {"index": 0, "embedding": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]},
    ]}

    def fake_urlopen(request, timeout):
        observed["url"] = request.full_url
        observed["auth"] = request.get_header("Authorization")
        observed["body"] = json.loads(request.data.decode())
        observed["timeout"] = timeout
        return FakeResponse(json.dumps(payload).encode())

    monkeypatch.setattr(embedding_module, "open_no_redirect", fake_urlopen)
    provider = OpenAICompatibleEmbeddings("https://embedding.example/v1", "test-key", "embed-model", dimensions=8)
    vectors = provider.embed(["alpha", "beta"])
    assert vectors[0][0] == 1.0 and vectors[1][1] == 1.0
    assert observed["url"] == "https://embedding.example/v1/embeddings"
    assert observed["auth"] == "Bearer test-key"
    assert observed["body"] == {"model": "embed-model", "input": ["alpha", "beta"], "dimensions": 8}


def test_embedding_adapter_requires_complete_configuration(monkeypatch):
    monkeypatch.setenv("PROBATUM_EMBEDDING_BASE_URL", "https://example.test/v1")
    monkeypatch.delenv("PROBATUM_EMBEDDING_API_KEY", raising=False)
    monkeypatch.setenv("PROBATUM_EMBEDDING_MODEL", "embed-model")
    with pytest.raises(EmbeddingError, match="incomplete embedding configuration"):
        OpenAICompatibleEmbeddings.from_env()


def test_stale_memory_invalidates_open_conflict_candidates(tmp_path):
    store = Store(str(tmp_path / "stale-conflict.db"))
    manager = MemoryManager(store, "user-a")
    manager.create("Preferred tone", "Use detailed responses.")
    new = manager.create("Preferred tone", "Use concise responses.")
    conflict_id = new["conflict_candidates"][0]["id"]
    manager.update(new["id"], status="STALE")
    assert manager.conflicts() == []
    archived = store.get_memory_conflict(conflict_id, "user-a")
    assert archived["status"] == "INVALIDATED_MEMORY_CHANGED"


def test_revalidation_creates_fresh_conflict_snapshot(tmp_path):
    store = Store(str(tmp_path / "revalidate-conflict.db"))
    manager = MemoryManager(store, "user-a")
    manager.create("Preferred tone", "Use detailed responses.")
    new = manager.create("Preferred tone", "Use concise responses.")
    old_id = new["conflict_candidates"][0]["id"]
    manager.update(new["id"], status="STALE")
    revived = manager.revalidate(new["id"])
    assert revived["status"] == "ACTIVE"
    active_conflicts = manager.conflicts()
    assert len(active_conflicts) == 1
    assert active_conflicts[0]["id"] != old_id
    assert active_conflicts[0]["new_memory_version"] == revived["version"]


def test_memory_edit_without_embedding_provider_still_purges_old_vector(tmp_path):
    store = Store(str(tmp_path / "edit-without-provider.db"))
    embedding_manager = MemoryManager(store, "user-a", FakeEmbedder())
    item = embedding_manager.create("Transport preference", "Prefers compact cars.")
    assert store.get_memory_embedding(item["id"], 1, FakeEmbedder.identity, item["content_sha256"]) is not None
    lexical_manager = MemoryManager(store, "user-a")
    updated = lexical_manager.update(item["id"], content="Prefers electric vehicles.")
    assert updated["version"] == 2
    assert store.get_memory_embedding(item["id"], 1, FakeEmbedder.identity, item["content_sha256"]) is None
