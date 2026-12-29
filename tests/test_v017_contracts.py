from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest
from pydantic import ValidationError

from probatum.capabilities.base import Cap
from probatum.compiler.spec import compile_spec
from probatum.contracts.domain import (
    ArtifactRecord, AssuranceProfile, CapabilityManifest, CheckResult, Clarification, CompiledTaskSpecification, Ownership,
    ContextManifest, ContextPacket, ContextRequirementSet, ExecutionPlan, HumanReview,
    JobRecord, MemoryRecord, NodeExecutionResult, OutcomeAssuranceRecord, SkillManifest,
    SourceRecord, TaskAggregateUpdate, TaskEvent, TaskPayload, TaskRecord, TenantRecord,
    ToolAction, ToolGrant, ToolManifest, UserRecord, WorkerLease, contract_schema_catalogue,
)
from probatum.contracts.intent import Criterion, IntentContract, IntentStatus
from probatum.kernel.store import Conflict, SQL, Store
from probatum.orchestration.plan import build_plan
from probatum.orchestration.registry import REGISTRY
from probatum.tools.broker import ToolBroker
from probatum.kernel.repositories import ProbatumRepository


def make_store(tmp_path):
    store = Store(str(tmp_path / "probatum.db"))
    store.create("t1", "Prepare a grounded analysis", "alice")
    return store


def test_contract_catalogue_is_versioned_and_contains_required_domain_types():
    names = {row["contract"] for row in contract_schema_catalogue()}
    expected = {
        "TaskRecord", "Ownership", "UserRecord", "TenantRecord", "IntentContract", "Clarification",
        "ContextRequirementSet", "SourceRecord", "ContextManifest", "ContextPacket",
        "CompiledTaskSpecification", "CapabilityManifest", "ToolManifest", "ExecutionPlan",
        "PlanNode", "NodeExecutionResult", "ArtifactRecord", "CheckResult", "VerificationResult",
        "EvaluationResult", "AuditResult", "AssuranceProfile", "OutcomeAssuranceRecord",
        "MemoryRecord", "SkillManifest", "JobRecord", "WorkerLease", "HumanReview", "ToolGrant", "ToolAction",
    }
    assert expected <= names
    catalogue = contract_schema_catalogue()
    assert all(row["schema_version"] and row["supported_schema_versions"] and
               row["serialization_format"] == "pydantic-json" for row in catalogue)
    assert all(row["backward_compatibility"] and row["migration_behavior"] for row in catalogue)
    assert next(row for row in catalogue if row["contract"] == "IntentContract")["schema_version"] == "2.0"
    assert next(row for row in catalogue if row["contract"] == "ExecutionPlan")["schema_version"] == "3.0"


def test_strict_contract_rejects_unknown_fields_and_unsupported_versions_but_aggregate_preserves_extensions():
    with pytest.raises(ValidationError):
        Ownership(tenant_id="t", owner_user_id="u", surprise="drop")
    with pytest.raises(ValidationError, match="unsupported Ownership schema_version"):
        Ownership(tenant_id="t", owner_user_id="u", schema_version="9.0")
    with pytest.raises(ValidationError, match="unsupported TaskRecord schema_version"):
        TaskRecord(task_id="t", tenant_id="tenant:u", owner_id="u", original_request="x",
                   state="RECEIVED", version=1, schema_version="9.0")
    task = TaskRecord(task_id="t", tenant_id="tenant:u", owner_id="u", original_request="hello",
                      state="RECEIVED", version=1, future_extension={"value": 2})
    assert task.model_dump()["future_extension"] == {"value": 2}


def test_typed_task_update_preserves_unknown_fields_and_enforces_optimistic_version(tmp_path):
    store = make_store(tmp_path)
    update = TaskAggregateUpdate(task_id="t1", expected_version=1, state="INTENT_DRAFTING",
                                 payload=TaskPayload.model_validate({"new_field": {"x": 1}}), reason="add field")
    updated = store.update_task(update)
    assert updated.version == 2 and updated.model_dump()["new_field"] == {"x": 1}
    with pytest.raises(Conflict):
        store.update_task(update)
    assert store.get_task("t1").model_dump()["new_field"] == {"x": 1}


def test_context_contracts_validate_hashes_and_packet_ranges():
    digest = hashlib.sha256(b"hello").hexdigest()
    source = SourceRecord(kind="file", ref="a.txt", sha256=digest, chars=5)
    manifest = ContextManifest(created_at="2026-01-01T00:00:00Z", items=[source],
                               sufficiency_disposition="SUFFICIENT")
    packet = ContextPacket(packet_id="p", task_id="t", manifest_id="m", created_at="2026-01-01T00:00:00Z",
                           source_ranges=[{"source_id": 1, "ref": "a.txt", "sha256": digest,
                                           "extraction_status": "OK", "char_start": 0, "char_end": 5}],
                           total_chars=5)
    assert manifest.items[0].sha256 == digest and packet.source_ranges[0].char_end == 5
    with pytest.raises(ValidationError):
        SourceRecord(kind="file", ref="bad", sha256="not-a-hash")
    with pytest.raises(ValidationError):
        ContextPacket(packet_id="p", task_id="t", manifest_id="m", created_at="now",
                      source_ranges=[{"source_id": 1, "ref": "a", "sha256": digest,
                                      "extraction_status": "OK", "char_start": 8, "char_end": 2}])


def test_compiler_returns_canonical_task_specification():
    contract = IntentContract(
        contract_id="ic_t", task_id="t", original_request="Summarize the supplied report.",
        original_request_hash=hashlib.sha256(b"Summarize the supplied report.").hexdigest(),
        desired_outcome="A source-grounded summary", acceptance_criteria=(Criterion(id="c1", text="Preserve figures"),),
        intent_status=IntentStatus.CONFIRMED, confirmed_by="user", confirmed_at="2026-01-01T00:00:00Z",
        confirmed_version=1,
    )
    rec = {"task_id": "t", "original_request": contract.original_request, "contract": contract.model_dump(),
           "manifest": {"limitations": [], "context_coverage": {}}}
    spec = compile_spec(rec)
    typed = CompiledTaskSpecification.model_validate(spec)
    assert typed.task_id == "t" and typed.criteria[0].id == "c1"


def test_execution_plan_and_capability_catalogue_are_canonical():
    manifest = REGISTRY.catalogue()[0]
    assert CapabilityManifest.model_validate(manifest).capability_id == manifest["capability_id"]
    plan = build_plan({"task_family": "project_planning", "brief": "plan", "criteria": []})
    assert ExecutionPlan.model_validate(plan).task_family == "project_planning"
    assert plan["execution_mode"] == "PLAN_ONLY"


def test_tool_catalogue_is_canonical_and_read_only():
    tools = ToolBroker.catalogue()
    typed = [ToolManifest.model_validate(row) for row in tools]
    assert typed and all(x.access_class == "READ" for x in typed)


def test_migration_registry_is_repeatable_and_preserves_legacy_rows(tmp_path):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as db:
        db.executescript(SQL)
        db.execute("INSERT INTO tasks(id,original,state,version,data,owner_id) VALUES('legacy','old request','RECEIVED',1,'{}','legacy-user')")
        db.execute("INSERT INTO sources(task_id,kind,ref,sha256,text,trust,status,flags) VALUES('legacy','file','old.txt',?,'old text','user','OK','[]')",
                   (hashlib.sha256(b"old text").hexdigest(),))
    store = Store(path)
    assert store.schema_version() == 9
    assert store.get_task("legacy").tenant_id == "tenant:legacy-user"
    assert store.sources("legacy")[0]["ref"] == "old.txt"
    # Reopening does not reapply or mutate already-recorded migrations.
    reopened = Store(path)
    assert reopened.schema_version() == 9
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 9


def test_migration_from_schema_v3_to_latest_preserves_live_task_data(tmp_path):
    import probatum.kernel.migrations as migrations
    path = str(tmp_path / "schema-v3.db")
    original_migrations = migrations.MIGRATIONS
    try:
        with sqlite3.connect(path) as db:
            db.executescript(SQL)
            migrations.MIGRATIONS = original_migrations[:3]
            migrations.apply_migrations(db)
            db.execute("INSERT INTO tasks(id,original,state,version,data,owner_id,tenant_id) VALUES('live','Keep this request','RECEIVED',1,'{}','alice','tenant:alice')")
        # Reopen using the full registry; migrations 4 through 7 should apply.
        migrations.MIGRATIONS = original_migrations
        upgraded = Store(path)
        assert upgraded.schema_version() == 9
        assert upgraded.get_task("live").original_request == "Keep this request"
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 9
            assert db.execute("SELECT count(*) FROM tool_action_events").fetchone()[0] == 0
    finally:
        migrations.MIGRATIONS = original_migrations


def test_schema_v5_to_v6_and_v7_migrations_preserve_existing_task_data(tmp_path):
    import probatum.kernel.migrations as migrations
    path = str(tmp_path / "schema-v5.db")
    original = migrations.MIGRATIONS
    try:
        with sqlite3.connect(path) as db:
            db.executescript(SQL)
            migrations.MIGRATIONS = original[:5]
            migrations.apply_migrations(db)
            db.execute("INSERT INTO tasks(id,original,state,version,data,owner_id,tenant_id) VALUES('v5-task','Preserve this request','RECEIVED',1,'{}','alice','tenant:alice')")
            db.execute("INSERT INTO tool_call_idempotency(tenant_id,task_id,tool_id,idempotency_key,request_sha256,status,action_id,started_at,updated_at) VALUES('tenant:alice','v5-task','web_search','key-digest','request-digest','SUCCEEDED','operation-1','now','now')")
            db.commit()
            migrations.MIGRATIONS = original[:6]
            migrations.apply_migrations(db)
            assert db.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 6
        migrations.MIGRATIONS = original
        upgraded = Store(path)
        assert upgraded.schema_version() == 9
        assert upgraded.get_task("v5-task").original_request == "Preserve this request"
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT status FROM tool_call_idempotency WHERE task_id='v5-task'").fetchone()[0] == "SUCCEEDED"
            assert db.execute("SELECT count(*) FROM tool_grant_events").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 9
    finally:
        migrations.MIGRATIONS = original


def test_migration_refuses_a_newer_unknown_schema(tmp_path):
    path = str(tmp_path / "future-schema.db")
    with sqlite3.connect(path) as db:
        db.executescript(SQL)
        db.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT NOT NULL,checksum TEXT NOT NULL,applied_at TEXT NOT NULL)")
        db.execute("INSERT INTO schema_migrations VALUES(99,'future','unknown','now')")
    from probatum.kernel.migrations import SchemaVersionError
    with pytest.raises(SchemaVersionError, match="newer than this Probatum build supports"):
        Store(path)

def test_tenant_and_user_records_are_typed_without_exposing_password_hash(tmp_path):
    store = make_store(tmp_path)
    user = store.create_user("u1", "USER@example.com", "salt", "hash")
    assert UserRecord.model_validate({k: v for k, v in user.items() if k != "id"}).email == "user@example.com"
    tenant = store.tenant_record("u1")
    assert TenantRecord.model_validate(tenant).tenant_id == "tenant:u1"
    assert "password_hash" not in user


def test_memory_records_are_hash_bound_and_typed(tmp_path):
    store = make_store(tmp_path)
    item = store.add_memory("m1", "alice", "USER", "Preference", "clear and concise")
    record = MemoryRecord.model_validate(item)
    assert record.content_sha256 == hashlib.sha256(record.content.encode()).hexdigest()
    assert store.get_memory_record("m1", "alice").id == "m1"


def test_job_records_and_worker_leases_are_canonical(tmp_path):
    store = make_store(tmp_path)
    queued = store.enqueue_job("t1", "job-key", {"intent": "run"})
    assert JobRecord.model_validate(queued).tenant_id == "tenant:alice"
    claimed = store.claim_job("worker-1", job_id=queued["id"])
    assert claimed is not None
    lease = WorkerLease(job_id=claimed["id"], worker_id="worker-1", lease_token=claimed["lease_token"],
                        lease_generation=claimed["lease_generation"], lease_until=claimed["lease_until"],
                        heartbeat_at=claimed["heartbeat_at"])
    assert lease.lease_generation == 1
    assert store.worker_lease(queued["id"]).lease_token == lease.lease_token


def test_artifacts_are_immutable_and_lineage_is_task_scoped(tmp_path):
    store = make_store(tmp_path)
    store.add_source("t1", "file", "one.txt", hashlib.sha256(b"one").hexdigest(), "one", "user", "OK", [])
    artifact_id = store.add_artifact("t1", "node_a", "findings", "{}", producer_capability_id="research_worker",
                                     producer_capability_version="1.0", source_refs=[1])
    child = store.add_artifact("t1", "node_b", "report", "{}", producer_capability_id="report_writer",
                               producer_capability_version="1.0", input_artifact_ids=[artifact_id], source_refs=[1])
    records = store.artifact_records("t1", latest_only=False)
    assert records[1].input_artifact_ids == [artifact_id]
    assert records[0].source_refs == [1]
    with pytest.raises(ValueError, match="not part of task"):
        store.add_artifact("t1", "node_c", "report", "x", input_artifact_ids=[9999])
    with sqlite3.connect(store.path) as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("UPDATE artifacts SET content='tampered' WHERE id=?", (artifact_id,))


def test_node_execution_results_are_append_only_and_hash_bound(tmp_path):
    store = make_store(tmp_path)
    aid = store.add_artifact("t1", "node_b", "report", "content", producer_capability_id="report_writer",
                             producer_capability_version="1.0")
    sha = store.artifacts("t1")[0]["sha256"]
    result = NodeExecutionResult(node_id="node_b", capability_id="report_writer", capability_version="1.0",
        status="SUCCEEDED", attempt_count=1, input_artifact_ids=[], output_artifact_id=aid, output_sha256=sha)
    saved = store.record_node_result("t1", result)
    assert store.node_execution_results("t1")[0].output_sha256 == saved.output_sha256
    with pytest.raises(ValueError, match="different plan node"):
        store.record_node_result("t1", result.model_copy(update={"node_id": "node_other", "attempt_count": 2}))
    with pytest.raises(Conflict):
        store.record_node_result("t1", result.model_copy(update={"status": "FAILED_FINAL"}))
    with sqlite3.connect(store.path) as db, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM node_execution_results")


def test_assurance_checks_are_bound_to_the_artifact_examined(tmp_path):
    store = make_store(tmp_path)
    aid = store.add_artifact("t1", "report", "report", "body")
    artifact = store.artifacts("t1")[0]
    check = CheckResult(check_id="t1:final:citations", check_type="VALIDATOR", subject_artifact_id=aid,
                        subject_hash=artifact["sha256"], status="PASS")
    assert store.add_check_result("t1", check).subject_hash == artifact["sha256"]
    assert len(store.check_results("t1")) == 1
    with pytest.raises(ValueError, match="does not match"):
        store.add_check_result("t1", check.model_copy(update={"check_id": "bad", "subject_hash": "0" * 64}))


def test_event_chain_detects_tampering_and_is_append_only(tmp_path):
    store = make_store(tmp_path)
    store.append_event("t1", "TEST_EVENT", "SYSTEM", "test", {"v": 1})
    assert store.verify_event_chain("t1")["status"] == "PASS"
    with sqlite3.connect(store.path) as db:
        db.execute("DROP TRIGGER audit_events_no_update")
        db.execute("UPDATE audit_events SET payload='{}' WHERE task_id='t1' AND sequence=1")
    assert store.verify_event_chain("t1")["status"] == "FAIL"


def test_store_transaction_rolls_back_failed_multi_record_work(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(RuntimeError):
        with store.transaction() as db:
            db.execute("INSERT INTO searches(task_id,query) VALUES('t1','partial')")
            raise RuntimeError("abort transaction")
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM searches WHERE task_id='t1'").fetchone()[0] == 0


def test_human_review_projection_is_typed(tmp_path):
    store = make_store(tmp_path)
    created = store.create_review_request("rev1", "t1", "alice", "PLAN_APPROVAL", "Approve plan", "Review this plan",
                                          {"plan": "p1"}, "review-key", task_version=1)
    record = store.human_review_record("rev1", "alice")
    assert isinstance(record, HumanReview) and record.snapshot_sha256 == created["snapshot_sha256"]


def test_skill_manifest_projection_is_typed(tmp_path):
    store = make_store(tmp_path)
    manifest = SkillManifest(skill_id="sk1", name="Test skill", version=1, owner_id="alice",
                             workflow_graph={"nodes": [{"id": "write", "capability_id": "report_writer",
                                                         "capability_version": "1.0", "depends_on": []}]},
                             capability_refs=[("report_writer", "1.0")], tool_permissions=[]).model_dump(mode="json")
    store.add_skill("sk1", "t1", "Test skill", manifest)
    assert store.get_skill_manifest("sk1", "alice").capability_refs == [("report_writer", "1.0")]


def test_tool_action_contract_rejects_unsafe_or_incomplete_records():
    digest = hashlib.sha256(b"request").hexdigest()
    action = ToolAction(action_id="a1", task_id="t1", tool_id="web_search", tool_version="1.0",
                        scope="web_search:read", status="STARTED", idempotency_key="key",
                        request_sha256=digest, started_at="2026-01-01T00:00:00Z")
    assert action.status == "STARTED"
    with pytest.raises(ValidationError):
        ToolAction(action_id="a2", task_id="t1", tool_id="web_search", tool_version="1.0",
                   scope="web_search:read", status="DONE", idempotency_key="key",
                   request_sha256=digest, started_at="now")


def test_clarifications_are_persisted_as_typed_additive_events(tmp_path):
    store = make_store(tmp_path)
    item = Clarification(clarification_id="cl1", task_id="t1", tenant_id="tenant:alice",
                         question="Which audience?", answer="Researchers", answered_by="alice",
                         answered_at="2026-01-01T00:00:00Z", applies_to_contract_version=1)
    store.add_clarification(item)
    assert store.clarifications("t1")[0].answer == "Researchers"
    with pytest.raises(PermissionError):
        store.add_clarification(item.model_copy(update={"clarification_id": "cl2", "tenant_id": "tenant:other"}))


def test_tool_action_lifecycle_is_typed_hash_bound_and_append_only(tmp_path):
    store = make_store(tmp_path)
    digest = hashlib.sha256(b"query").hexdigest()
    start = ToolAction(action_id="act1", task_id="t1", tool_id="web_search", tool_version="1.0",
        scope="web_search:read", status="STARTED", idempotency_key="key1", authorized_by="alice",
        request_sha256=digest, started_at="2026-01-01T00:00:00Z")
    end = start.model_copy(update={"status": "SUCCEEDED", "result_sha256": hashlib.sha256(b"[]").hexdigest(),
                                   "finished_at": "2026-01-01T00:00:01Z"})
    store.record_tool_action(start)
    store.record_tool_action(end)
    assert [x.status for x in store.tool_actions("t1")] == ["STARTED", "SUCCEEDED"]
    with pytest.raises(Conflict):
        store.record_tool_action(start.model_copy(update={"started_at": "2026-01-01T00:00:02Z"}))
    with sqlite3.connect(store.path) as db, pytest.raises(sqlite3.IntegrityError, match="append-only"):
        db.execute("DELETE FROM tool_action_events")


def test_assurance_profile_is_canonical_and_enforced():
    from probatum.assurance.profiles import assurance_profile, required_gates
    from probatum.assurance.profiles import family_assurance_profile
    profile = assurance_profile("STRICT")
    family = family_assurance_profile("project_planning", "STRICT")
    assert isinstance(profile, AssuranceProfile) and profile.blind_required
    assert family.profile_id == "project_planning:STRICT" and family.blind_required
    assert "blind" in required_gates("STRICT")


def test_check_results_use_specialized_contracts(tmp_path):
    from probatum.contracts.domain import VerificationResult, EvaluationResult
    store = make_store(tmp_path)
    aid = store.add_artifact("t1", "evidence", "evidence", "data")
    digest = store.artifacts("t1")[0]["sha256"]
    verifier = {"check_id": "verify1", "check_type": "VERIFIER", "subject_artifact_id": aid,
                "subject_hash": digest, "status": "PASS"}
    evaluator = {"check_id": "eval1", "check_type": "BLIND", "subject_artifact_id": aid,
                 "subject_hash": digest, "status": "PASS"}
    store.add_check_result("t1", verifier)
    store.add_check_result("t1", evaluator)
    stored = store.check_results("t1")
    assert isinstance(stored[0], VerificationResult)
    assert isinstance(stored[1], EvaluationResult)


def test_intake_persists_each_answer_as_a_versioned_clarification(tmp_path):
    from probatum.intent.intake import Intake

    class Model:
        calls = 0
        def ask(self, system, prompt, schema):
            self.calls += 1
            if self.calls == 1:
                return schema.model_validate({"desired_outcome": "Audience-aware summary",
                    "acceptance_criteria": ["Address intended audience"],
                    "decision_critical_unknowns": ["Who is the audience?"]})
            return schema.model_validate({"desired_outcome": "Audience-aware summary",
                "acceptance_criteria": ["Address intended audience"], "decision_critical_unknowns": []})

    store = Store(str(tmp_path / "clarification-intake.db"))
    intake = Intake(store, Model())
    task_id = intake.receive("Prepare a summary")
    draft = intake.draft(task_id)
    assert draft["state"] == "CLARIFICATION_REQUIRED"
    intake.draft(task_id, "Researchers")
    clarifications = store.clarifications(task_id)
    assert len(clarifications) == 1
    assert clarifications[0].question == "Who is the audience?"
    assert clarifications[0].applies_to_contract_version == draft["contract"]["version"]


def test_tool_broker_persists_started_and_succeeded_action_records(tmp_path):
    from probatum.tools.search import Hit
    store = make_store(tmp_path)
    broker = ToolBroker(store, lambda query: [Hit(url="https://example.test", title="Example", text="evidence", full=True)])
    from probatum.tools.broker import ToolPrincipal
    task = store.get_task("t1")
    from tests.tool_helpers import grant_tool
    grant_tool(store, "t1", "web_search", ["web_search:read"], version="1.1")
    principal = ToolPrincipal(actor_id=task.owner_id, tenant_id=task.tenant_id,
        granted_scopes=frozenset({"web_search:read"}), task_permissions=frozenset({"web_search:read"}))
    results = broker.web_search("t1", "safe test query", principal=principal)
    assert len(results) == 1
    actions = store.tool_actions("t1")
    assert [action.status for action in actions] == ["STARTED", "SUCCEEDED"]
    assert actions[0].request_sha256 == actions[1].request_sha256
    assert actions[1].result_sha256


def test_tool_broker_persists_failure_without_secret_query_text(tmp_path):
    store = make_store(tmp_path)
    def fail(_query):
        raise RuntimeError("provider down")
    with pytest.raises(RuntimeError):
        from probatum.tools.broker import ToolPrincipal
        task = store.get_task("t1")
        from tests.tool_helpers import grant_tool
        grant_tool(store, "t1", "web_search", ["web_search:read"], version="1.1")
        principal = ToolPrincipal(actor_id=task.owner_id, tenant_id=task.tenant_id,
            granted_scopes=frozenset({"web_search:read"}), task_permissions=frozenset({"web_search:read"}))
        ToolBroker(store, fail).web_search("t1", "do not log this query", principal=principal)
    actions = store.tool_actions("t1")
    assert [action.status for action in actions] == ["STARTED", "FAILED"]
    assert actions[-1].error_type == "RuntimeError"
    assert "do not log this query" not in json.dumps(actions, default=str)


def test_store_implements_typed_repository_contract(tmp_path):
    store = make_store(tmp_path)
    assert isinstance(store, ProbatumRepository)


def test_migration_checksum_covers_upgrade_definition_and_detects_drift(tmp_path):
    import probatum.kernel.migrations as migrations
    path = str(tmp_path / "migration-drift.db")
    original = migrations.MIGRATIONS
    try:
        with sqlite3.connect(path) as db:
            db.executescript(SQL)
            migrations.apply_migrations(db)
        changed = list(original)
        last = changed[-1]
        changed[-1] = migrations.Migration(last.version, last.name,
            lambda db: db.execute("CREATE TABLE drifted_migration_marker(id INTEGER)"), last.recovery)
        migrations.MIGRATIONS = tuple(changed)
        with sqlite3.connect(path) as db:
            with pytest.raises(migrations.SchemaVersionError, match="incompatible"):
                migrations.apply_migrations(db)
    finally:
        migrations.MIGRATIONS = original


def test_failed_migration_rolls_back_schema_changes_and_registry_row(tmp_path):
    import probatum.kernel.migrations as migrations
    path = str(tmp_path / "migration-rollback.db")
    original = migrations.MIGRATIONS

    def fail_after_ddl(db):
        db.execute("CREATE TABLE should_rollback(id INTEGER)")
        raise RuntimeError("migration failed")

    try:
        migrations.MIGRATIONS = (migrations.Migration(1, "deliberate_failure", fail_after_ddl),)
        with sqlite3.connect(path) as db:
            with pytest.raises(RuntimeError, match="migration failed"):
                migrations.apply_migrations(db)
            assert db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='should_rollback'").fetchone() is None
            assert db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 0
    finally:
        migrations.MIGRATIONS = original


def test_concurrent_task_updates_commit_exactly_one_optimistic_version(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = make_store(tmp_path)
    gate = Barrier(2)

    def write(marker):
        update = TaskAggregateUpdate(
            task_id="t1", expected_version=1, state="INTENT_DRAFTING",
            payload=TaskPayload.model_validate({"concurrent_writer": marker}), reason=f"writer:{marker}",
        )
        gate.wait(timeout=5)
        try:
            return store.update_task(update).version
        except Conflict:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, ("a", "b")))
    assert sorted(map(str, results)) == ["2", "CONFLICT"]
    record = store.get_task("t1")
    assert record.version == 2
    assert record.concurrent_writer in {"a", "b"}
