from __future__ import annotations

import hashlib
import ipaddress
import json
import time
import uuid
from email.message import Message

import pytest
from pydantic import ValidationError

from probatum.contracts.domain import ToolGrant, ToolManifest
from probatum.kernel.store import Conflict, Store
from probatum.tools.broker import (AmbiguousToolResult, ToolBroker, ToolExecutionError, ToolOutcomeUnknown,
                              ToolPrincipal, ToolTimeout)
from probatum.tools.fetch import FetchError, SafeWebFetcher
from probatum.tools.registry import ToolRegistrationError, ToolRegistry, validate_json_schema


def make_store(tmp_path, *tasks):
    store = Store(str(tmp_path / "tools.db"))
    for task_id, owner in tasks or (("task-a", "alice"),):
        store.create(task_id, "Compare public sources", owner)
    return store


def grant_tool(store, task_id, tool_id="unit_tool", scope="unit:read", version="1.0"):
    from datetime import datetime, timedelta, timezone
    task = store.get_task(task_id); now = datetime.now(timezone.utc)
    return store.add_tool_grant(ToolGrant(grant_id="tg_test_" + uuid.uuid4().hex[:16],
        task_id=task_id, tenant_id=task.tenant_id, owner_id=task.owner_id,
        tool_id=tool_id, tool_version=version, scopes=[scope], status="GRANTED",
        granted_by=task.owner_id, created_at=now.isoformat(),
        expires_at=(now + timedelta(days=30)).isoformat(), reason="Test consent."))


def principal(store, task_id="task-a", scopes=("web_search:read",), *, actor=None, tenant=None, task_scopes=None):
    task = store.get_task(task_id)
    return ToolPrincipal(actor_id=actor or task.owner_id, tenant_id=tenant or task.tenant_id,
        granted_scopes=frozenset(scopes), task_permissions=frozenset(task_scopes if task_scopes is not None else scopes))


def manifest(tool_id="unit_tool", *, scope="unit:read", per_task=10, per_tenant=100,
             cost=1, max_cost=100, timeout=5, access="READ", approval=False):
    return ToolManifest(tool_id=tool_id, version="1.0", description="A deterministic test adapter.",
        input_schema={"type": "object", "required": ["value"], "additionalProperties": False,
                      "properties": {"value": {"type": "string", "minLength": 1, "maxLength": 50}}},
        output_schema={"type": "object", "required": ["value"], "additionalProperties": False,
                       "properties": {"value": {"type": "string"}}},
        required_scopes=[scope], access_class=access,
        side_effect_level="EXTERNAL_WRITE" if access == "WRITE" else "NONE",
        timeout_seconds=timeout, rate_limit={"per_tenant": per_tenant, "per_task": per_task, "window_seconds": 60},
        cost_model={"unit": "test_unit", "provider": "test", "cost_units": cost,
                    "max_per_task": per_task, "max_cost_per_task": max_cost,
                    "max_cost_per_tenant": 1000, "max_result_bytes": 10000},
        idempotent=True, reconciliation="READ_ONLY_RETRY_SAFE" if access == "READ" else "READ_BACK_REQUIRED",
        approval_required=approval)


def test_registry_requires_versioned_manifest_and_prevents_active_version_replacement():
    registry = ToolRegistry()
    spec = manifest()
    handler = lambda inputs: {"value": inputs["value"]}
    registry.register(spec, handler)
    assert registry.get("unit_tool").manifest.version == "1.0"
    with pytest.raises(ToolRegistrationError):
        registry.register(spec, handler)
    with pytest.raises(ToolRegistrationError):
        registry.register({**spec.model_dump(), "version": "2.0"}, handler)


def test_tool_input_and_output_schema_are_enforced():
    with pytest.raises(ValueError, match="missing required"):
        validate_json_schema({}, manifest().input_schema)
    with pytest.raises(ValueError, match="unsupported field"):
        validate_json_schema({"value": "x", "command": "run"}, manifest().input_schema)
    with pytest.raises(ValueError, match="invalid string length"):
        validate_json_schema({"value": ""}, manifest().input_schema)


def test_broker_requires_authenticated_owner_tenant_and_granted_scope(tmp_path):
    store = make_store(tmp_path)
    registry = ToolRegistry()
    registry.register(manifest(), lambda data: {"value": data["value"]})
    broker = ToolBroker(store, registry=registry)
    with pytest.raises(PermissionError, match="user has not granted"):
        broker.execute("task-a", "unit_tool", {"value": "hi"},
            principal=principal(store, scopes=("unit:read",), task_scopes=("unit:read",)), idempotency_key="k1")
    assert store.audit_events("task-a")[-1]["event_type"] == "TOOL_CALL_DENIED"
    grant_tool(store, "task-a")
    with pytest.raises(KeyError):
        broker.execute("task-a", "unit_tool", {"value": "hi"},
            principal=principal(store, scopes=("unit:read",), actor="mallory"), idempotency_key="k2")
    with pytest.raises(PermissionError, match="tenant"):
        broker.execute("task-a", "unit_tool", {"value": "hi"},
            principal=principal(store, scopes=("unit:read",), tenant="tenant:mallory"), idempotency_key="k3")
    assert store.tool_actions("task-a") == []


def test_pinned_skill_permission_is_an_independent_tool_boundary(tmp_path):
    store = make_store(tmp_path)
    task = store.get_task("task-a")
    payload = task.model_dump(mode="json")
    payload["skill"] = {"id": "skill-x", "version": 1, "manifest": {"tool_permissions": []}}
    store.save("task-a", task.version, task.state, payload, "attach approved skill permission fixture")
    grant_tool(store, "task-a")
    registry = ToolRegistry(); registry.register(manifest(), lambda data: {"value": data["value"]})
    broker = ToolBroker(store, registry=registry)
    with pytest.raises(PermissionError, match="pinned skill"):
        broker.execute("task-a", "unit_tool", {"value": "hi"},
            principal=ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
                granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"})),
            idempotency_key="k1")


def test_contract_authorized_tools_restricts_direct_user_action(tmp_path):
    store = make_store(tmp_path)
    task = store.get_task("task-a")
    payload = task.model_dump(mode="json")
    payload["contract"] = {
        "schema_version": "2.0", "contract_id": "ic-a", "task_id": "task-a", "version": 1,
        "original_request": task.original_request,
        "original_request_hash": hashlib.sha256(task.original_request.encode()).hexdigest(),
        "desired_outcome": "compare sources", "acceptance_criteria": [], "constraints": {},
        "must_preserve": [], "prohibited_actions": [], "decision_critical_unknowns": [],
        "permitted_assumptions": [], "authorized_tools": ["files:read"], "required_approvals": [],
        "intent_status": "DRAFT", "confirmed_by": None, "confirmed_at": None, "confirmed_version": None,
    }
    store.save("task-a", task.version, task.state, payload, "test intent tool scope")
    grant_tool(store, "task-a")
    registry = ToolRegistry(); registry.register(manifest(), lambda data: {"value": data["value"]})
    broker = ToolBroker(store, registry=registry)
    with pytest.raises(PermissionError, match="intent contract"):
        broker.execute("task-a", "unit_tool", {"value": "hi"},
            principal=ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
                granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"})),
            idempotency_key="k1")


def test_broker_persists_action_lifecycle_redacted_idempotency_and_result_cache(tmp_path):
    store = make_store(tmp_path)
    calls = []
    registry = ToolRegistry()
    registry.register(manifest(), lambda data: (calls.append(data["value"]) or {"value": data["value"]}))
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    first = broker.execute("task-a", "unit_tool", {"value": "evidence"}, principal=actor, idempotency_key="private-idem-secret")
    second = broker.execute("task-a", "unit_tool", {"value": "evidence"}, principal=actor, idempotency_key="private-idem-secret")
    assert first["cached"] is False and second["cached"] is True
    assert first["result_sha256"] == second["result_sha256"]
    assert calls == ["evidence"]
    actions = store.tool_actions("task-a")
    assert [item.status for item in actions] == ["STARTED", "SUCCEEDED"]
    assert actions[0].idempotency_key == hashlib.sha256(b"private-idem-secret").hexdigest()
    assert "private-idem-secret" not in json.dumps([x.model_dump(mode="json") for x in actions])
    events = store.audit_events("task-a")
    assert [e["event_type"] for e in events] == ["TASK_CREATED", "TOOL_GRANT_CREATED", "TOOL_CALL_STARTED", "TOOL_CALL_COMPLETED"]
    assert "evidence" not in json.dumps(events)
    assert events[-1]["payload"]["cost_units"] == 1


def test_idempotency_key_cannot_be_reused_for_different_input(tmp_path):
    store = make_store(tmp_path)
    registry = ToolRegistry(); registry.register(manifest(), lambda data: {"value": data["value"]})
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    broker.execute("task-a", "unit_tool", {"value": "one"}, principal=actor, idempotency_key="same-key")
    with pytest.raises(Conflict, match="different request"):
        broker.execute("task-a", "unit_tool", {"value": "two"}, principal=actor, idempotency_key="same-key")
    assert len(store.tool_actions("task-a")) == 2


def test_persistent_task_call_and_cost_budgets_are_enforced(tmp_path):
    store = make_store(tmp_path)
    registry = ToolRegistry(); registry.register(manifest(per_task=3, max_cost=2, cost=1), lambda data: {"value": data["value"]})
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    for value in ("one", "two"):
        broker.execute("task-a", "unit_tool", {"value": value}, principal=actor, idempotency_key=value)
    with pytest.raises(Conflict, match="budget exhausted"):
        broker.execute("task-a", "unit_tool", {"value": "three"}, principal=actor, idempotency_key="three")
    # Only the two accepted calls were actually executed and recorded.
    assert len([x for x in store.tool_actions("task-a") if x.status == "STARTED"]) == 2


def test_tenant_rate_limit_is_shared_across_tasks(tmp_path):
    store = make_store(tmp_path, ("task-a", "alice"), ("task-b", "alice"))
    registry = ToolRegistry(); registry.register(manifest(per_task=5, per_tenant=1), lambda data: {"value": data["value"]})
    broker = ToolBroker(store, registry=registry)
    grant_tool(store, "task-a"); grant_tool(store, "task-b")
    actor_a = principal(store, "task-a", scopes=("unit:read",))
    actor_b = principal(store, "task-b", scopes=("unit:read",))
    broker.execute("task-a", "unit_tool", {"value": "one"}, principal=actor_a, idempotency_key="one")
    with pytest.raises(Conflict, match="tenant tool rate"):
        broker.execute("task-b", "unit_tool", {"value": "two"}, principal=actor_b, idempotency_key="two")


def test_external_write_tools_are_denied_without_exact_approval_resolver(tmp_path):
    store = make_store(tmp_path)
    registry = ToolRegistry(); registry.register(manifest("external_write", scope="records:write", access="WRITE", approval=True),
        lambda data: {"value": data["value"]})
    grant_tool(store, "task-a", tool_id="external_write", scope="records:write")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"records:write"}), task_permissions=frozenset({"records:write"}), approval_ref="approval-1")
    with pytest.raises(PermissionError, match="disabled"):
        broker.execute("task-a", "external_write", {"value": "draft"}, principal=actor, idempotency_key="write-1")
    assert store.tool_actions("task-a") == []


def test_tool_timeout_is_unknown_and_blocks_automatic_replay(tmp_path):
    store = make_store(tmp_path)
    registry = ToolRegistry()
    registry.register(manifest(timeout=1), lambda data: (time.sleep(1.3) or {"value": data["value"]}))
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    with pytest.raises(ToolTimeout, match="UNKNOWN"):
        broker.execute("task-a", "unit_tool", {"value": "slow"}, principal=actor, idempotency_key="slow-1")
    with pytest.raises(Conflict, match="unknown outcome"):
        broker.execute("task-a", "unit_tool", {"value": "slow"}, principal=actor, idempotency_key="slow-1")
    assert [x.status for x in store.tool_actions("task-a")] == ["STARTED", "UNKNOWN"]


def test_safe_fetcher_blocks_private_ip_literals_and_private_dns_results():
    fetcher = SafeWebFetcher(resolver=lambda *a, **k: [(None, None, None, None, ("127.0.0.1", 80))])
    with pytest.raises(FetchError, match="private"):
        fetcher({"url": "http://example.test/"})
    with pytest.raises(FetchError, match="credentials"):
        fetcher({"url": "http://user:pass@example.test/"})
    literal = SafeWebFetcher(resolver=lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 80))])
    with pytest.raises(FetchError, match="private"):
        literal({"url": "http://127.0.0.1/"})


def test_safe_fetcher_strips_active_html_and_caps_response_body():
    class Response:
        headers = Message()
        def __init__(self, body):
            self.body = body
            self.headers["Content-Type"] = "text/html; charset=utf-8"
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def geturl(self): return "https://example.test/page"
        def read(self, count=-1): return self.body[:count]
    class Opener:
        def __init__(self, body): self.response = Response(body)
        def open(self, request, timeout): return self.response
    resolver = lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))]
    html = b"<html><script>steal()</script><nav>menu</nav><main><h1>Useful title</h1><p>Public content.</p></main></html>"
    result = SafeWebFetcher(opener=Opener(html), resolver=resolver)({"url": "https://example.test/page"})
    assert "Useful title" in result["text"] and "Public content" in result["text"]
    assert "steal" not in result["text"] and "menu" not in result["text"]
    with pytest.raises(FetchError, match="size limit"):
        SafeWebFetcher(opener=Opener(b"x" * 20), resolver=resolver, max_bytes=10)({"url": "https://example.test/"})


def test_fetch_tool_routes_through_broker_and_records_provenance(tmp_path):
    store = make_store(tmp_path)
    fetcher = lambda inputs: {"url": inputs["url"], "text": "Fetched public content.",
        "content_type": "text/plain", "bytes_read": 23, "full": True}
    grant_tool(store, "task-a", tool_id="web_fetch", scope="web_fetch:read")
    broker = ToolBroker(store, fetcher=fetcher)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"web_fetch:read"}), task_permissions=frozenset({"web_fetch:read"}))
    result = broker.web_fetch("task-a", "https://example.test/page", principal=actor, idempotency_key="page-1")
    assert result["output"]["text"] == "Fetched public content."
    actions = store.tool_actions("task-a")
    assert [x.tool_id for x in actions] == ["web_fetch", "web_fetch"]
    assert actions[-1].status == "SUCCEEDED" and actions[-1].provider == "public_web"


def test_explicit_tool_grants_are_version_pinned_revocable_and_audited(tmp_path):
    store = make_store(tmp_path)
    grant_tool(store, "task-a")
    grant = store.authorized_tool_grant("task-a", "alice", "tenant:alice", "unit_tool", "1.0", ["unit:read"])
    assert grant is not None and grant.status == "GRANTED"
    assert grant.scopes == ["unit:read"]
    assert store.authorized_tool_grant("task-a", "alice", "tenant:alice", "unit_tool", "2.0", ["unit:read"]) is None
    revoked = store.revoke_tool_grant(grant.grant_id, "task-a", "alice", "user requested revocation")
    assert revoked.status == "REVOKED"
    assert store.authorized_tool_grant("task-a", "alice", "tenant:alice", "unit_tool", "1.0", ["unit:read"]) is None
    history = store.tool_grants("task-a", "alice", include_revoked=True)
    assert len(history) == 1 and history[0].status == "REVOKED"
    assert [e["event_type"] for e in store.audit_events("task-a")][-2:] == ["TOOL_GRANT_CREATED", "TOOL_GRANT_REVOKED"]
    with pytest.raises(Exception):
        store.revoke_tool_grant(grant.grant_id, "task-a", "mallory", "not owner")


def test_expired_tool_grant_does_not_authorize_operation(tmp_path):
    store = make_store(tmp_path)
    from datetime import datetime, timedelta, timezone
    task = store.get_task("task-a")
    expired = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    store.add_tool_grant(ToolGrant(grant_id="tg_expired", task_id="task-a", tenant_id=task.tenant_id,
        owner_id=task.owner_id, tool_id="unit_tool", tool_version="1.0", scopes=["unit:read"],
        status="GRANTED", granted_by=task.owner_id, created_at=expired, expires_at=expired))
    registry = ToolRegistry(); registry.register(manifest(), lambda data: {"value": data["value"]})
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    with pytest.raises(PermissionError, match="user has not granted"):
        broker.execute("task-a", "unit_tool", {"value": "x"}, principal=actor, idempotency_key="expired")
    assert store.audit_events("task-a")[-1]["event_type"] == "TOOL_CALL_DENIED"


def test_tool_grant_events_are_database_append_only(tmp_path):
    import sqlite3
    store = make_store(tmp_path)
    grant = grant_tool(store, "task-a")
    with sqlite3.connect(store.path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE tool_grant_events SET grant_json='{}' WHERE grant_id=?", (grant.grant_id,))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM tool_grant_events WHERE grant_id=?", (grant.grant_id,))


def test_tool_registry_rejects_unsupported_schema_and_missing_scope():
    registry = ToolRegistry()
    with pytest.raises(ToolRegistrationError, match="unsupported schema keyword"):
        registry.register({**manifest().model_dump(), "input_schema": {"$ref": "#/definitions/unsafe"}}, lambda x: x)
    with pytest.raises(ToolRegistrationError, match="non-empty scopes"):
        registry.register({**manifest().model_dump(), "required_scopes": []}, lambda x: x)


def test_safe_fetcher_revalidates_redirects_before_following():
    class RedirectResponse:
        def __init__(self):
            self.headers = Message()
            self.headers["Location"] = "http://127.0.0.1/admin"
            self.status = 302
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def geturl(self): return "https://example.test/start"
        def read(self, count=-1): return b""
    class Opener:
        def open(self, url, timeout): return RedirectResponse()
    fetcher = SafeWebFetcher(opener=Opener(),
        resolver=lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    with pytest.raises(FetchError, match="private"):
        fetcher({"url": "https://example.test/start"})


def test_tavily_adapter_has_a_bounded_retry_deadline(monkeypatch):
    from urllib.error import URLError
    from probatum.tools.search import SearchError, Tavily
    calls = []
    def fail(request, timeout):
        calls.append(timeout)
        raise URLError("simulated outage")
    monkeypatch.setattr("probatum.tools.search.open_no_redirect", fail)
    monkeypatch.setattr("probatum.tools.search.time.sleep", lambda _seconds: None)
    adapter = Tavily(key="test-key")
    with pytest.raises(SearchError):
        adapter("public query")
    assert calls == [15, 15]


def test_ambiguous_remote_response_is_unknown_and_cannot_be_replayed(tmp_path):
    store = make_store(tmp_path)
    calls = []
    def handler(data):
        calls.append(data["value"])
        raise AmbiguousToolResult("provider accepted the operation but the response was lost")
    registry = ToolRegistry(); registry.register(manifest(), handler)
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    with pytest.raises(ToolOutcomeUnknown, match="ambiguous remote outcome"):
        broker.execute("task-a", "unit_tool", {"value": "remote"}, principal=actor, idempotency_key="ambiguous-1")
    with pytest.raises(Conflict, match="unknown outcome"):
        broker.execute("task-a", "unit_tool", {"value": "remote"}, principal=actor, idempotency_key="ambiguous-1")
    assert calls == ["remote"]
    assert [item.status for item in store.tool_actions("task-a")] == ["STARTED", "UNKNOWN"]


def test_non_idempotent_failed_operation_requires_reconciliation_before_retry(tmp_path):
    store = make_store(tmp_path)
    calls = []
    def handler(data):
        calls.append(data["value"])
        raise RuntimeError("remote acknowledgement unavailable")
    non_idempotent = manifest().model_copy(update={"idempotent": False, "reconciliation": "NONE"})
    registry = ToolRegistry(); registry.register(non_idempotent, handler)
    grant_tool(store, "task-a")
    broker = ToolBroker(store, registry=registry)
    actor = ToolPrincipal(actor_id="alice", tenant_id="tenant:alice",
        granted_scopes=frozenset({"unit:read"}), task_permissions=frozenset({"unit:read"}))
    with pytest.raises(RuntimeError, match="acknowledgement"):
        broker.execute("task-a", "unit_tool", {"value": "once"}, principal=actor, idempotency_key="non-idem-1")
    with pytest.raises(Conflict, match="requires reconciliation"):
        broker.execute("task-a", "unit_tool", {"value": "once"}, principal=actor, idempotency_key="non-idem-1")
    assert calls == ["once"]
