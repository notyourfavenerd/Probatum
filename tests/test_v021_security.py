"""v0.21 identity, authorization, tenant isolation and privacy regressions."""
from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.kernel.store import Store
from probatum.security.secrets import SecretConfigurationError, load_secret, redact_mapping, redact_text
from tests.test_context import Fake

TOKEN = "v021-local-demo-token-keep-private"


def _client(tmp_path, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.delenv("PROBATUM_ENV", raising=False)
        monkeypatch.delenv("ENVIRONMENT", raising=False)
        monkeypatch.delenv("PROBATUM_AUTH_SECRET", raising=False)
        monkeypatch.delenv("PROBATUM_AUTH_SECRET_FILE", raising=False)
    app = create_app(Fake(), str(tmp_path / "v021.db"), TOKEN)
    return TestClient(app)


def _register(client: TestClient, email: str, password: str = "Very-Strong-Password-2026!"):
    response = client.post("/auth/register", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(payload["recovery_codes"]) == 10
    return payload


def _auth(token: str):
    return {"Authorization": f"Bearer {token}"}


def test_registration_login_sessions_password_rotation_and_recovery_are_revocable(tmp_path):
    client = _client(tmp_path)
    account = _register(client, "owner@example.test")
    original_token = account["access_token"]
    assert "password_hash" not in json.dumps(account)
    assert "salt" not in json.dumps(account)

    second_login = client.post("/auth/login", json={
        "email": "owner@example.test", "password": "Very-Strong-Password-2026!"})
    assert second_login.status_code == 200, second_login.text
    second_token = second_login.json()["access_token"]

    sessions = client.get("/auth/sessions", headers=_auth(second_token))
    assert sessions.status_code == 200
    assert len(sessions.json()["items"]) == 2
    assert all("token" not in key.lower() for item in sessions.json()["items"] for key in item)
    original_session = next(x for x in sessions.json()["items"] if x["active"] and x["session_id"] != sessions.json()["current_session_id"])
    revoked = client.delete(f"/auth/sessions/{original_session['session_id']}", headers=_auth(second_token))
    assert revoked.status_code == 200
    assert client.get("/me", headers=_auth(original_token)).status_code == 401
    assert client.get("/me", headers=_auth(second_token)).status_code == 200

    changed = client.post("/auth/password", headers=_auth(second_token), json={
        "current_password": "Very-Strong-Password-2026!",
        "new_password": "Another-Strong-Password-2026!"})
    assert changed.status_code == 200, changed.text
    assert client.get("/me", headers=_auth(second_token)).status_code == 401
    fresh_login = client.post("/auth/login", json={
        "email": "owner@example.test", "password": "Another-Strong-Password-2026!"})
    assert fresh_login.status_code == 200

    code = account["recovery_codes"][0]
    accepted = client.post("/auth/recover", json={
        "email": "owner@example.test", "recovery_code": code,
        "new_password": "Recovered-Password-2026!"})
    assert accepted.status_code == 202
    # Recovery revokes every active session, not only the browser that submitted it.
    assert client.get("/me", headers=_auth(fresh_login.json()["access_token"])).status_code == 401
    recovered_login = client.post("/auth/login", json={
        "email": "owner@example.test", "password": "Recovered-Password-2026!"})
    assert recovered_login.status_code == 200
    reused = client.post("/auth/recover", json={
        "email": "owner@example.test", "recovery_code": code,
        "new_password": "Reuse-Must-Fail-2026!"})
    assert reused.status_code == 202
    assert client.post("/auth/login", json={
        "email": "owner@example.test", "password": "Reuse-Must-Fail-2026!"}).status_code == 422


def test_workspace_roles_task_sharing_and_revocation_are_enforced_in_repository(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "alice@example.test")
    bob = _register(client, "bob@example.test")
    charlie = _register(client, "charlie@example.test")
    ha, hb, hc = _auth(alice["access_token"]), _auth(bob["access_token"]), _auth(charlie["access_token"])

    task = client.post("/tasks", headers=ha, json={"text": "A private task for Alice"})
    assert task.status_code == 200, task.text
    task_id = task.json()["task_id"]
    assert client.get(f"/tasks/{task_id}", headers=hb).status_code == 404

    tenants = client.get("/tenants", headers=ha).json()["items"]
    tenant_id = tenants[0]["tenant_id"]
    added = client.post(f"/tenants/{tenant_id}/members", headers=ha,
                        json={"email": "bob@example.test", "role": "VIEWER"})
    assert added.status_code == 201, added.text
    assert client.get(f"/tasks/{task_id}", headers=hb).status_code == 404

    shared = client.post(f"/tasks/{task_id}/sharing", headers=ha, json={"visibility": "TENANT_SHARED"})
    assert shared.status_code == 200, shared.text
    assert client.get(f"/tasks/{task_id}", headers=hb).status_code == 200
    assert any(x["task_id"] == task_id for x in client.get("/tasks", headers=hb).json()["items"])
    denied_write = client.post(f"/tasks/{task_id}/answers", headers=hb, json={"text": "viewer cannot edit"})
    assert denied_write.status_code == 403

    role = client.patch(f"/tenants/{tenant_id}/members/{bob['user']['id']}", headers=ha,
                        json={"role": "ADMIN"})
    assert role.status_code == 200, role.text
    # Admins cannot create another admin or demote/remove an existing admin.
    forbidden_admin = client.post(f"/tenants/{tenant_id}/members", headers=hb,
                                  json={"email": "charlie@example.test", "role": "ADMIN"})
    assert forbidden_admin.status_code == 403
    forbidden_owner = client.delete(f"/tenants/{tenant_id}/members/{alice['user']['id']}", headers=hb)
    assert forbidden_owner.status_code == 403
    assert client.get(f"/tenants/{tenant_id}/security-events", headers=hb).status_code == 200

    removed = client.delete(f"/tenants/{tenant_id}/members/{bob['user']['id']}", headers=ha)
    assert removed.status_code == 200
    assert client.get(f"/tasks/{task_id}", headers=hb).status_code == 404
    assert client.get("/tenants", headers=hc).json()["items"]


def test_project_sharing_respects_viewer_and_editor_roles(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "project-owner@example.test")
    bob = _register(client, "project-collab@example.test")
    ha, hb = _auth(alice["access_token"]), _auth(bob["access_token"])
    tenant_id = client.get("/tenants", headers=ha).json()["items"][0]["tenant_id"]
    assert client.post(f"/tenants/{tenant_id}/members", headers=ha,
                       json={"email": "project-collab@example.test", "role": "MEMBER"}).status_code == 201
    source = client.post("/projects/editorial/sources", headers=ha, json={
        "filename": "guide.md", "text": "Project guidance for an editorial workflow."})
    assert source.status_code == 200, source.text
    grant = client.post("/projects/editorial/members", headers=ha, json={
        "email": "project-collab@example.test", "role": "VIEWER"})
    assert grant.status_code == 201, grant.text
    listed = client.get("/projects/editorial/sources", headers=hb)
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1
    viewer_write = client.post("/projects/editorial/sources", headers=hb, json={
        "filename": "new.md", "text": "A viewer must not be able to write."})
    assert viewer_write.status_code == 403

    membership = client.get("/projects/editorial/members", headers=ha).json()["items"][0]
    bob_id = membership["user_id"]
    assert client.delete(f"/projects/editorial/members/{bob_id}", headers=ha).status_code == 200
    assert client.get("/projects/editorial/sources", headers=hb).json()["items"] == []


def test_authentication_rate_limits_and_generic_recovery_responses(tmp_path):
    client = _client(tmp_path)
    for i in range(5):
        response = client.post("/auth/register", json={
            "email": f"rate{i}@example.test", "password": "Rate-Limit-Password-2026!"})
        assert response.status_code == 200
    blocked = client.post("/auth/register", json={
        "email": "sixth@example.test", "password": "Rate-Limit-Password-2026!"})
    assert blocked.status_code == 429

    # Unknown accounts and bad recovery codes have the same accepted response.
    unknown = client.post("/auth/recover", json={
        "email": "missing@example.test", "recovery_code": "invalid-code-123",
        "new_password": "Replacement-Password-2026!"})
    assert unknown.status_code == 202
    known = client.post("/auth/recover", json={
        "email": "rate0@example.test", "recovery_code": "invalid-code-123",
        "new_password": "Replacement-Password-2026!"})
    assert known.status_code == 202
    assert unknown.json() == known.json()


def test_secret_files_redaction_and_production_configuration(tmp_path, monkeypatch):
    secret_file = tmp_path / "provider.key"
    secret_file.write_text("very-private-provider-key\n", encoding="utf-8")
    monkeypatch.delenv("PROBATUM_TEST_SECRET", raising=False)
    monkeypatch.setenv("PROBATUM_TEST_SECRET_FILE", str(secret_file))
    assert load_secret("PROBATUM_TEST_SECRET", required=True, minimum_length=10) == "very-private-provider-key"
    monkeypatch.setenv("PROBATUM_TEST_SECRET", "also-private")
    with pytest.raises(SecretConfigurationError):
        load_secret("PROBATUM_TEST_SECRET")
    monkeypatch.delenv("PROBATUM_TEST_SECRET", raising=False)
    monkeypatch.delenv("PROBATUM_TEST_SECRET_FILE", raising=False)

    redacted = redact_text("Authorization: Bearer abcdefghijklmnopqrstuvwxyz api_key=sk-verysecret password=secret123")
    assert "abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "sk-verysecret" not in redacted
    assert "secret123" not in redacted
    mapping = redact_mapping({"password": "p", "nested": [{"api_key": "k", "label": "safe"}]})
    assert mapping["password"] == "[REDACTED]"
    assert mapping["nested"][0]["api_key"] == "[REDACTED]"

    monkeypatch.setenv("PROBATUM_ENV", "production")
    monkeypatch.delenv("PROBATUM_TOKEN", raising=False)
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "a" * 48)
    monkeypatch.setenv("PROBATUM_REQUIRE_MALWARE_SCAN", "0")
    with pytest.raises(RuntimeError, match="PROBATUM_REQUIRE_MALWARE_SCAN=1"):
        create_app(Fake(), str(tmp_path / "production.db"))
    monkeypatch.setenv("PROBATUM_REQUIRE_MALWARE_SCAN", "1")
    monkeypatch.setenv("PROBATUM_CORS_ORIGINS", "*")
    with pytest.raises(RuntimeError, match="wildcard CORS"):
        create_app(Fake(), str(tmp_path / "production-cors.db"))
    monkeypatch.delenv("PROBATUM_ENV", raising=False)
    monkeypatch.delenv("PROBATUM_AUTH_SECRET", raising=False)
    monkeypatch.delenv("PROBATUM_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("PROBATUM_REQUIRE_MALWARE_SCAN", raising=False)


def test_security_headers_and_validation_never_echo_secret_fields(tmp_path):
    client = _client(tmp_path)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"

    bad = client.post("/auth/register", json={"email": "not-an-email", "password": "this password is too short"})
    assert bad.status_code == 422
    assert "this password is too short" not in bad.text


def test_security_event_records_are_hash_checked_and_admin_scoped(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "audit-admin@example.test")
    bob = _register(client, "audit-member@example.test")
    ha, hb = _auth(alice["access_token"]), _auth(bob["access_token"])
    tenant_id = client.get("/tenants", headers=ha).json()["items"][0]["tenant_id"]
    assert client.post(f"/tenants/{tenant_id}/members", headers=ha,
                       json={"email": "audit-member@example.test", "role": "MEMBER"}).status_code == 201
    assert client.get(f"/tenants/{tenant_id}/security-events", headers=hb).status_code == 403
    events = client.get(f"/tenants/{tenant_id}/security-events", headers=ha)
    assert events.status_code == 200, events.text
    assert any(item["event_type"] == "TENANT_MEMBER_ADDED" for item in events.json()["items"])
    membership_events = client.get(f"/tenants/{tenant_id}/membership-events", headers=ha)
    assert membership_events.status_code == 200, membership_events.text
    assert any(item["event_type"] == "MEMBER_ADDED" for item in membership_events.json()["items"])
    member_event = next(item for item in membership_events.json()["items"] if item["event_type"] == "MEMBER_ADDED")
    assert "email_sha256" not in member_event["payload"]
    assert "audit-member@example.test" not in json.dumps(member_event["payload"])

    store = Store(str(tmp_path / "v021.db"))
    with store._connect() as db:
        # Simulate offline disk tampering: application-level writes are blocked
        # by append-only triggers, but integrity verification must still detect
        # a privileged out-of-band modification.
        db.execute("DROP TRIGGER security_events_no_update")
        db.execute("UPDATE security_events SET detail_json='{}' WHERE id=(SELECT MAX(id) FROM security_events)")
        db.execute("DROP TRIGGER tenant_membership_events_no_update")
        db.execute("UPDATE tenant_membership_events SET payload_json='{}' WHERE id=(SELECT MAX(id) FROM tenant_membership_events)")
    with pytest.raises(ValueError, match="hash mismatch"):
        store.security_events(tenant_id, alice["user"]["id"])
    with pytest.raises(ValueError, match="payload hash mismatch"):
        store.tenant_membership_events(tenant_id, alice["user"]["id"])


def test_migration_v8_adds_identity_security_tables_without_changing_existing_rows(tmp_path):
    store = Store(str(tmp_path / "migration-v8.db"))
    assert store.schema_version() == 9
    store.create("legacy-task", "preserve this existing request", owner_id="legacy-owner")
    with store._connect() as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
        assert "visibility" in cols
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='password_recovery_codes'").fetchone()
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='project_memberships'").fetchone()
    reopened = Store(str(tmp_path / "migration-v8.db"))
    assert reopened.get("legacy-task")["original_request"] == "preserve this existing request"
    assert reopened.schema_version() == 9


def test_shared_task_view_does_not_expose_private_reusable_skill_manifest(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "skill-owner@example.test")
    bob = _register(client, "skill-reader@example.test")
    ha, hb = _auth(alice["access_token"]), _auth(bob["access_token"])
    task = client.post("/tasks", headers=ha, json={"text": "Private workflow source context"}).json()
    task_id = task["task_id"]
    tenant_id = client.get("/tenants", headers=ha).json()["items"][0]["tenant_id"]
    assert client.post(f"/tenants/{tenant_id}/members", headers=ha,
                       json={"email": "skill-reader@example.test", "role": "VIEWER"}).status_code == 201
    from probatum.contracts.domain import SkillManifest
    store = Store(str(tmp_path / "v021.db"))
    manifest = SkillManifest(skill_id="skill-private", name="Private workflow", version=1,
        owner_id=alice["user"]["id"], workflow_graph={"nodes": [{"id": "private-node"}], "edges": []},
        tool_permissions=["not-shared"], description="Sensitive workflow details").model_dump(mode="json")
    manifest.update({"trigger_definition": {"positive_examples": [], "negative_examples": ["not this task"]},
        "input_schema": {}, "context_requirements": {}, "memory_policy": {},
        "validation_contracts": [], "evaluation_rubric": {}, "recovery_policy": {},
        "completion_contract": {}, "test_results": {"results": []},
        "test_suite": {"cases": [{"id": key} for key in ("happy_path", "no_usable_source", "missing_input")]},
        "approval_status": "DRAFT", "created_from_task_refs": []})
    store.add_skill("skill-private", task_id, "Private workflow", manifest)
    assert client.post(f"/tasks/{task_id}/sharing", headers=ha,
                       json={"visibility": "TENANT_SHARED"}).status_code == 200
    owner_view = client.get(f"/tasks/{task_id}", headers=ha)
    reader_view = client.get(f"/tasks/{task_id}", headers=hb)
    assert owner_view.status_code == 200
    assert owner_view.json()["workflow"]["id"] == "skill-private"
    assert reader_view.status_code == 200
    assert reader_view.json()["workflow"] is None
    assert reader_view.json()["tool_grants"] == []
    assert client.get("/skills/skill-private", headers=hb).status_code == 404


def test_workspace_removal_revokes_project_membership_and_read_access(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "workspace-admin@example.test")
    bob = _register(client, "workspace-editor@example.test")
    ha, hb = _auth(alice["access_token"]), _auth(bob["access_token"])
    tenant_id = client.get("/tenants", headers=ha).json()["items"][0]["tenant_id"]
    assert client.post(f"/tenants/{tenant_id}/members", headers=ha,
                       json={"email": "workspace-editor@example.test", "role": "MEMBER"}).status_code == 201
    source = client.post("/projects/workspace-docs/sources", headers=ha,
                         json={"filename": "doc.md", "text": "private workspace content"})
    assert source.status_code == 200
    assert client.post("/projects/workspace-docs/members", headers=ha,
                       json={"email": "workspace-editor@example.test", "role": "VIEWER"}).status_code == 201
    assert len(client.get("/projects/workspace-docs/sources", headers=hb).json()["items"]) == 1
    assert client.delete(f"/tenants/{tenant_id}/members/{bob['user']['id']}", headers=ha).status_code == 200
    assert client.get("/projects/workspace-docs/sources", headers=hb).json()["items"] == []
    with pytest.raises(KeyError):
        Store(str(tmp_path / "v021.db")).project_source(source.json()["id"], bob["user"]["id"])


def test_cross_tenant_task_job_memory_and_project_identifiers_are_not_authority(tmp_path):
    client = _client(tmp_path)
    alice = _register(client, "resource-owner@example.test")
    bob = _register(client, "resource-guesser@example.test")
    ha, hb = _auth(alice["access_token"]), _auth(bob["access_token"])
    task = client.post("/tasks", headers=ha, json={"text": "Owner-only task"}).json()
    task_id = task["task_id"]
    assert client.get(f"/tasks/{task_id}", headers=hb).status_code == 404
    assert client.get(f"/tasks/{task_id}/events", headers=hb).status_code == 404
    assert client.get(f"/tasks/{task_id}/assurance", headers=hb).status_code == 404
    store = Store(str(tmp_path / "v021.db"))
    queued = store.enqueue_job(task_id, "cross-tenant-test-job", payload={"kind": "TASK_RUN"})
    assert client.get(f"/jobs/{queued['id']}", headers=hb).status_code == 404
    assert client.get(f"/jobs/{queued['id']}/events", headers=hb).status_code == 404
    memory = client.post("/memory", headers=ha, json={"label": "private", "content": "owner-only memory", "scope": "USER"})
    assert memory.status_code == 200, memory.text
    memory_id = memory.json().get("id") or memory.json().get("memory_id")
    assert memory_id
    assert client.get(f"/memory/{memory_id}", headers=hb).status_code == 404
    project = client.post("/projects/owner-only/sources", headers=ha,
                          json={"filename": "private.md", "text": "private project text"})
    assert project.status_code == 200
    assert client.get("/projects/owner-only/sources", headers=hb).json()["items"] == []
    assert client.delete(f"/projects/owner-only/sources/{project.json()['id']}", headers=hb).status_code == 404


def test_audit_and_job_logs_redact_secrets_before_persistence(tmp_path):
    store = Store(str(tmp_path / "redaction.db"))
    store.create("redact-task", "original", owner_id="redact-owner")
    store.append_event("redact-task", "TEST_SECRET", "SYSTEM", "test", {
        "access_token": "secret-access-value", "nested": {"api_key": "secret-api-value", "note": "Bearer abcdefghijklmnopqrstuvwxyz"}})
    events = store.audit_events("redact-task")
    payload = json.dumps(events[-1]["payload"])
    assert "secret-access-value" not in payload
    assert "secret-api-value" not in payload
    assert "abcdefghijklmnopqrstuvwxyz" not in payload
    assert "[REDACTED]" in payload


def test_production_refuses_insecure_database_and_unencrypted_object_storage(tmp_path, monkeypatch):
    from probatum.storage.factory import object_store_from_env
    monkeypatch.setenv("PROBATUM_ENV", "production")
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "p" * 48)
    monkeypatch.setenv("PROBATUM_REQUIRE_MALWARE_SCAN", "1")
    monkeypatch.setenv("PROBATUM_ALLOWED_HOSTS", "localhost,127.0.0.1")
    monkeypatch.delenv("PROBATUM_TOKEN", raising=False)
    monkeypatch.delenv("PROBATUM_OBJECT_STORE", raising=False)
    with pytest.raises(RuntimeError, match="production requires PostgreSQL"):
        create_app(Fake(), str(tmp_path / "not-postgres.db"))
    monkeypatch.setenv("PROBATUM_OBJECT_STORE", "local")
    monkeypatch.setenv("PROBATUM_OBJECT_STORE_ROOT", str(tmp_path / "objects"))  # not /data: needs root
    with pytest.raises(RuntimeError, match="encrypted volume"):
        object_store_from_env()
    monkeypatch.setenv("PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED", "1")
    monkeypatch.setenv("PROBATUM_OBJECT_SIGNING_SECRET", "o" * 48)
    assert object_store_from_env() is not None


def test_production_postgres_dsn_requires_tls_before_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_ENV", "production")
    monkeypatch.setenv("PROBATUM_OBJECT_STORE", "local")
    monkeypatch.setenv("PROBATUM_LOCAL_OBJECT_STORE_ENCRYPTED", "1")
    monkeypatch.setenv("PROBATUM_OBJECT_SIGNING_SECRET", "o" * 48)
    with pytest.raises(RuntimeError, match="sslmode=require or stronger"):
        Store("postgresql://probatum:secret@db.example.test/probatum?sslmode=disable")
    with pytest.raises(RuntimeError, match="sslmode=require or stronger"):
        Store("postgresql://probatum:secret@db.example.test/probatum")


def test_s3_object_storage_requires_server_side_encryption_in_production(monkeypatch):
    import sys
    from types import SimpleNamespace
    from probatum.storage.s3 import S3ObjectStore
    calls = []
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *a, **kw: calls.append((a, kw)) or object()))
    monkeypatch.setenv("PROBATUM_ENV", "production")
    monkeypatch.setenv("PROBATUM_S3_BUCKET", "probatum-test")
    monkeypatch.setenv("PROBATUM_S3_ENDPOINT_URL", "https://objects.example.test")
    monkeypatch.setenv("PROBATUM_S3_SERVER_SIDE_ENCRYPTION", "none")
    with pytest.raises(RuntimeError, match="requires server-side encryption"):
        S3ObjectStore.from_env()
    monkeypatch.setenv("PROBATUM_S3_SERVER_SIDE_ENCRYPTION", "AES256")
    assert S3ObjectStore.from_env()._encryption_args() == {"ServerSideEncryption": "AES256"}
    monkeypatch.setenv("PROBATUM_S3_ENDPOINT_URL", "http://objects.example.test")
    with pytest.raises(RuntimeError, match="must use HTTPS"):
        S3ObjectStore.from_env()


def test_production_requires_explicit_allowed_hosts_before_database_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("PROBATUM_ENV", "production")
    monkeypatch.setenv("PROBATUM_AUTH_SECRET", "p" * 48)
    monkeypatch.setenv("PROBATUM_REQUIRE_MALWARE_SCAN", "1")
    monkeypatch.delenv("PROBATUM_TOKEN", raising=False)
    monkeypatch.delenv("PROBATUM_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("PROBATUM_ALLOWED_HOSTS", raising=False)
    with pytest.raises(RuntimeError, match="explicit PROBATUM_ALLOWED_HOSTS"):
        create_app(Fake(), str(tmp_path / "production.db"))


def test_logging_filter_redacts_structured_secret_values_and_exception_text():
    import logging
    from probatum.security.logging import SecretRedactionFilter
    record = logging.LogRecord("probatum.test", logging.ERROR, __file__, 1,
        "provider failure payload={'api_key': 'leaky-key'} Bearer abcdefghijklmnopqrstuvwxyz", (), None)
    record.exc_info = (ValueError, ValueError("password=leaky-password"), None)
    assert SecretRedactionFilter().filter(record)
    rendered = record.getMessage() + str(record.exc_text or "")
    assert "leaky-key" not in rendered
    assert "leaky-password" not in rendered
    assert "abcdefghijklmnopqrstuvwxyz" not in rendered


def test_project_source_api_projection_never_exposes_storage_keys(tmp_path):
    store = Store(str(tmp_path / "project-metadata.db"))
    store.create_user("project-user", "project-user@example.test", "salt", "hash")
    item = store.add_project_source("project-source-secret", "project-user", "records", "project_file",
        "large.md", hashlib.sha256(b"body").hexdigest(), "body", "user_provided", "OK",
        metadata={"filename": "large.md", "object_storage": {"key": "private/tenant/path", "object_id": "obj_private"}})
    assert "object_storage" not in item["metadata"]
    assert "private/tenant/path" not in json.dumps(item)
    assert "obj_private" not in json.dumps(item)


def test_provider_boundary_redacts_credentials_from_model_visible_context(monkeypatch):
    """Stored source/request fidelity is separate from provider-visible content."""
    from pydantic import BaseModel
    from probatum.kernel.llm import HttpModel

    class Reply(BaseModel):
        ok: bool

    prompt = (
        "Review this repository. api_key=sk-provider-secret-value "
        "AWS AKIAABCDEFGHIJKLMNOP github_pat_abcdefghijklmnopqrstuvwxyz123456 "
        "slack xoxb-1234567890-abcdef "
        "-----BEGIN PRIVATE KEY-----\nMIIE-private-material\n-----END PRIVATE KEY-----"
    )
    captured = {}

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}}).encode()

    def fake_urlopen(request, timeout=60):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["authorization"] = request.get_header("Authorization")
        return Response()

    monkeypatch.setattr("probatum.kernel.llm.open_no_redirect", fake_urlopen)
    model = HttpModel("https://provider.example/v1", "outbound-provider-key-secret", "test-model", attempts=1)
    result = model.ask("System instructions", prompt, Reply)

    assert result.ok is True
    provider_text = json.dumps(captured["body"])
    for secret in (
        "sk-provider-secret-value", "AKIAABCDEFGHIJKLMNOP", "github_pat_abcdefghijklmnopqrstuvwxyz123456",
        "xoxb-1234567890-abcdef", "MIIE-private-material",
    ):
        assert secret not in provider_text
    assert "[REDACTED PRIVATE KEY]" in provider_text
    # The auth credential remains only in the request header, never in the prompt.
    assert captured["authorization"] == "Bearer outbound-provider-key-secret"
    assert "outbound-provider-key-secret" not in provider_text
    # The caller's immutable source text was not mutated by the provider boundary.
    assert "MIIE-private-material" in prompt


def test_redactor_handles_common_machine_credentials_and_pem_blocks():
    text = (
        "AWS=AKIAABCDEFGHIJKLMNOP Github=ghp_abcdefghijklmnopqrstuvwxyz123456 "
        "Stripe=sk_live_abcdefghijklmnopqrstuv Slack=xoxp-1234567890-abcdef "
        "-----BEGIN RSA PRIVATE KEY-----\nprivate-material\n-----END RSA PRIVATE KEY-----"
    )
    cleaned = redact_text(text)
    for secret in (
        "AKIAABCDEFGHIJKLMNOP", "ghp_abcdefghijklmnopqrstuvwxyz123456",
        "sk_live_abcdefghijklmnopqrstuv", "xoxp-1234567890-abcdef", "private-material",
    ):
        assert secret not in cleaned


def test_embedding_provider_redacts_credentials_without_mutating_source_text(monkeypatch):
    from probatum.context.embeddings import OpenAICompatibleEmbeddings

    original = "Source note: github_pat_abcdefghijklmnopqrstuvwxyz123456 and password=supersecretvalue"
    captured = {}

    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self):
            return json.dumps({"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}).encode()

    def fake_urlopen(request, timeout=45):
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return Response()

    monkeypatch.setattr("probatum.context.embeddings.open_no_redirect", fake_urlopen)
    adapter = OpenAICompatibleEmbeddings("https://embedding.example/v1", "embedding-secret", "test-embed")
    vectors = adapter.embed([original])
    provider_payload = json.dumps(captured["body"])
    assert vectors == [[0.1, 0.2, 0.3]]
    assert "github_pat_abcdefghijklmnopqrstuvwxyz123456" not in provider_payload
    assert "supersecretvalue" not in provider_payload
    assert "github_pat_abcdefghijklmnopqrstuvwxyz123456" in original


def test_configured_remote_model_endpoint_requires_tls_and_rejects_url_secrets(monkeypatch):
    from probatum.kernel.llm import HttpModel, ModelError

    monkeypatch.setenv("SECURITY_MODEL_API_KEY", "provider-key-that-is-not-in-url")
    monkeypatch.setenv("SECURITY_MODEL_MODEL", "secure-model")
    monkeypatch.setenv("SECURITY_MODEL_BASE_URL", "http://provider.example/v1")
    with pytest.raises(ModelError, match="must use HTTPS"):
        HttpModel.from_env("SECURITY_MODEL")
    monkeypatch.setenv("SECURITY_MODEL_BASE_URL", "https://user:password@provider.example/v1")
    with pytest.raises(ModelError, match="without credentials"):
        HttpModel.from_env("SECURITY_MODEL")
    monkeypatch.setenv("SECURITY_MODEL_BASE_URL", "https://provider.example/v1")
    assert HttpModel.from_env("SECURITY_MODEL").identity == "provider.example/secure-model"


def test_auth_rate_limit_reservations_are_atomic_across_concurrent_callers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    db_path = str(tmp_path / "auth-reservation.db")
    Store(db_path)
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    key = hashlib.sha256(b"concurrent-client").hexdigest()

    def attempt(_):
        return Store(db_path).reserve_auth_attempt("ip", key, 4, since)

    with ThreadPoolExecutor(max_workers=12) as pool:
        decisions = list(pool.map(attempt, range(12)))
    assert sum(decisions) == 4


def test_postgres_auth_rate_limit_reservation_is_cross_process_atomic(monkeypatch):
    import os
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    dsn = os.environ.get("PROBATUM_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set PROBATUM_TEST_POSTGRES_DSN to verify PostgreSQL advisory-lock rate limiting")
    key = hashlib.sha256(os.urandom(32)).hexdigest()
    since = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()

    def attempt(_):
        return Store(dsn).reserve_auth_attempt("ip", key, 3, since)

    with ThreadPoolExecutor(max_workers=10) as pool:
        decisions = list(pool.map(attempt, range(10)))
    assert sum(decisions) == 3


def test_production_compose_mounts_secret_files_read_only_for_api_and_worker():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    compose = (root / "compose.production.yaml").read_text(encoding="utf-8")
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    mount = "${PROBATUM_SECRETS_DIR:-./secrets}:/run/secrets/probatum:ro"
    assert compose.count(mount) == 2
    assert "PROBATUM_SECRETS_DIR=./secrets" in env_example
    assert "PROBATUM_AUTH_SECRET_FILE=/run/secrets/probatum/probatum_auth_secret" in env_example
    assert "PRIMARY_API_KEY_FILE=/run/secrets/probatum/primary_api_key" in env_example
    dockerignore = (root / ".dockerignore").read_text(encoding="utf-8")
    assert "secrets/" in dockerignore
    assert "backups/" in dockerignore


def test_failed_login_audit_uses_keyed_email_identifier(tmp_path):
    from probatum.api.auth import AuthManager

    secret = "auth-audit-test-secret-32-chars-minimum"
    store = Store(str(tmp_path / "auth-audit.db"))
    auth = AuthManager(store, secret=secret)
    auth.register("privacy@example.test", "Very-Strong-Password-2026!")
    with pytest.raises(ValueError):
        auth.login("privacy@example.test", "incorrect-password")

    with store._connect() as db:
        row = db.execute(
            "SELECT detail_json FROM security_events WHERE event_type='LOGIN_FAILED' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    details = json.loads(row[0])
    assert "privacy@example.test" not in json.dumps(details)
    assert "email_sha256" not in details
    assert details["email_key_hash"] == auth._key_hash("email", "privacy@example.test")
    assert details["email_key_hash"] != hashlib.sha256(b"privacy@example.test").hexdigest()
