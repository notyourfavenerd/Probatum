"""Versioned SQLite schema migration registry.

Migrations are additive and forward-only unless a migration explicitly declares
a tested downgrade. Each migration runs transactionally and is recorded by
version/name/checksum. Failed migrations roll back atomically; recovery is by
fixing the migration and rerunning, never by deleting user records.
"""
from __future__ import annotations

import hashlib
import inspect
import sqlite3
import textwrap
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable


class SchemaVersionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    upgrade: Callable[[sqlite3.Connection], None]
    recovery: str = "Forward-only: restore a verified backup if necessary, correct the migration, and rerun."

    @property
    def checksum(self) -> str:
        """Hash the migration definition as well as its stable identity.

        A name-only checksum would not detect an accidental edit to an
        already-applied migration function. Source text is stable across
        process runs; bytecode is the fallback for dynamically defined tests.
        """
        try:
            definition = textwrap.dedent(inspect.getsource(self.upgrade)).strip()
        except (OSError, TypeError):
            code = getattr(self.upgrade, "__code__", None)
            definition = repr((getattr(code, "co_code", b""),
                               getattr(code, "co_consts", ()),
                               getattr(code, "co_names", ())))
        material = "\n".join((str(self.version), self.name, self.recovery, definition))
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")}


def _ensure_column(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if column not in _columns(db, table):
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migration_1_legacy_schema_compatibility(db: sqlite3.Connection) -> None:
    """Formalize the pre-registry, conditional schema alterations."""
    _ensure_column(db, "tasks", "owner_id", "TEXT NOT NULL DEFAULT 'local-user'")
    _ensure_column(db, "memories", "scope_ref", "TEXT")
    _ensure_column(db, "memories", "provenance_json", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(db, "memories", "freshness_ttl_days", "INTEGER")
    _ensure_column(db, "sources", "metadata_json", "TEXT NOT NULL DEFAULT '{}'")
    for column, definition in {
        "payload_json": "TEXT NOT NULL DEFAULT '{}'", "lease_token": "TEXT",
        "lease_generation": "INTEGER NOT NULL DEFAULT 0", "heartbeat_at": "TEXT",
        "run_after": "TEXT", "max_attempts": "INTEGER NOT NULL DEFAULT 5",
    }.items():
        _ensure_column(db, "jobs", column, definition)
    db.execute("CREATE INDEX IF NOT EXISTS memories_owner_scope_ref ON memories(owner_id,scope,scope_ref,status)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_due ON jobs(status,run_after,created_at)")


def _migration_2_canonical_tenancy_and_artifact_lineage(db: sqlite3.Connection) -> None:
    # Single-user tenants are the safe compatibility mapping for the existing
    # owner model. A future membership/role release can add shared tenants.
    db.execute("CREATE TABLE IF NOT EXISTS tenants(id TEXT PRIMARY KEY,display_name TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS tenant_memberships(tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,role TEXT NOT NULL,status TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(tenant_id,user_id))")
    _ensure_column(db, "tasks", "tenant_id", "TEXT")
    for table in ("sources", "artifacts", "skills", "memories", "jobs", "review_requests", "project_sources"):
        _ensure_column(db, table, "tenant_id", "TEXT")

    now = datetime.now(timezone.utc).isoformat()
    owners = {str(r[0]) for r in db.execute("SELECT owner_id FROM tasks WHERE owner_id IS NOT NULL")}
    owners.update(str(r[0]) for r in db.execute("SELECT owner_id FROM memories WHERE owner_id IS NOT NULL"))
    owners.update(str(r[0]) for r in db.execute("SELECT owner_id FROM project_sources WHERE owner_id IS NOT NULL"))
    owners.update(str(r[0]) for r in db.execute("SELECT id FROM users"))
    for owner in sorted(owners):
        tenant_id = f"tenant:{owner}"
        db.execute("INSERT OR IGNORE INTO tenants(id,display_name,status,created_at) VALUES(?,?,?,?)",
                   (tenant_id, owner if owner != "local-user" else "Local workspace", "ACTIVE", now))
        db.execute("INSERT OR IGNORE INTO tenant_memberships(tenant_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)",
                   (tenant_id, owner, "OWNER", "ACTIVE", now))
        db.execute("UPDATE tasks SET tenant_id=? WHERE owner_id=? AND (tenant_id IS NULL OR tenant_id='')", (tenant_id, owner))
        db.execute("UPDATE memories SET tenant_id=? WHERE owner_id=? AND (tenant_id IS NULL OR tenant_id='')", (tenant_id, owner))
        db.execute("UPDATE project_sources SET tenant_id=? WHERE owner_id=? AND (tenant_id IS NULL OR tenant_id='')", (tenant_id, owner))
    for table in ("sources", "artifacts", "skills", "jobs", "review_requests"):
        db.execute(f"UPDATE {table} SET tenant_id=(SELECT tenant_id FROM tasks WHERE tasks.id={table}.task_id) WHERE tenant_id IS NULL OR tenant_id=''")

    # Artifact schema and lineage are persisted independently of the payload.
    for column, definition in {
        "content_schema_version": "TEXT NOT NULL DEFAULT '1.0'",
        "producer_capability_id": "TEXT NOT NULL DEFAULT 'system'",
        "producer_capability_version": "TEXT NOT NULL DEFAULT '1.0'",
        "input_artifact_ids_json": "TEXT NOT NULL DEFAULT '[]'",
        "source_refs_json": "TEXT NOT NULL DEFAULT '[]'",
    }.items():
        _ensure_column(db, "artifacts", column, definition)

    # Existing event/artifact tables are append-only in application code. DB
    # triggers make that invariant hold even if another caller bypasses Store.
    db.execute("CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events BEGIN SELECT RAISE(ABORT,'audit events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events BEGIN SELECT RAISE(ABORT,'audit events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT,'task events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT,'task events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS artifacts_no_update BEFORE UPDATE ON artifacts BEGIN SELECT RAISE(ABORT,'artifacts are immutable'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS artifacts_no_delete BEFORE DELETE ON artifacts BEGIN SELECT RAISE(ABORT,'artifacts are immutable'); END")
    db.execute("CREATE INDEX IF NOT EXISTS tasks_tenant_owner ON tasks(tenant_id,owner_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS sources_tenant_task ON sources(tenant_id,task_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS artifacts_tenant_task ON artifacts(tenant_id,task_id,id)")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_tenant_status ON jobs(tenant_id,status,created_at)")


def _migration_3_execution_and_assurance_records(db: sqlite3.Connection) -> None:
    """Persist typed node attempts and check results as append-only records."""
    db.execute("""CREATE TABLE IF NOT EXISTS node_execution_results(
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, node_id TEXT NOT NULL,
        attempt_count INTEGER NOT NULL, result_json TEXT NOT NULL, result_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(task_id,node_id,attempt_count))""")
    db.execute("CREATE INDEX IF NOT EXISTS node_results_task ON node_execution_results(task_id,node_id,attempt_count)")
    db.execute("""CREATE TABLE IF NOT EXISTS check_results(
        id TEXT NOT NULL, task_id TEXT NOT NULL, subject_artifact_id INTEGER,
        subject_hash TEXT, result_json TEXT NOT NULL, result_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL, PRIMARY KEY(task_id,id))""")
    db.execute("CREATE INDEX IF NOT EXISTS check_results_task ON check_results(task_id,created_at)")
    for table in ("node_execution_results", "check_results"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")


def _migration_4_canonical_tool_action_ledger(db: sqlite3.Connection) -> None:
    """Keep tool action state transitions as hash-bound, append-only contracts."""
    db.execute("""CREATE TABLE IF NOT EXISTS tool_action_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, action_id TEXT NOT NULL,
        status TEXT NOT NULL, action_json TEXT NOT NULL, action_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(task_id,action_id,status))""")
    db.execute("CREATE INDEX IF NOT EXISTS tool_actions_task ON tool_action_events(task_id,action_id,id)")
    db.execute("CREATE TRIGGER IF NOT EXISTS tool_action_events_no_update BEFORE UPDATE ON tool_action_events BEGIN SELECT RAISE(ABORT,'tool action events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS tool_action_events_no_delete BEFORE DELETE ON tool_action_events BEGIN SELECT RAISE(ABORT,'tool action events are append-only'); END")


def _migration_5_tool_registry_idempotency_and_limits(db: sqlite3.Connection) -> None:
    """Persist tool idempotency responses and tenant/task rate-limit windows."""
    db.execute("""CREATE TABLE IF NOT EXISTS tool_call_idempotency(
        tenant_id TEXT NOT NULL, task_id TEXT NOT NULL, tool_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL, status TEXT NOT NULL,
        action_id TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 1,
        response_json TEXT, response_sha256 TEXT, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id,task_id,tool_id,idempotency_key))""")
    db.execute("CREATE INDEX IF NOT EXISTS tool_call_idempotency_task ON tool_call_idempotency(task_id,tool_id,status)")
    db.execute("""CREATE TABLE IF NOT EXISTS tool_rate_windows(
        tenant_id TEXT NOT NULL, task_id TEXT NOT NULL, tool_id TEXT NOT NULL,
        window_start TEXT NOT NULL, call_count INTEGER NOT NULL DEFAULT 0,
        cost_units INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id,task_id,tool_id,window_start))""")
    db.execute("CREATE INDEX IF NOT EXISTS tool_rate_tenant ON tool_rate_windows(tenant_id,tool_id,window_start)")


def _migration_6_explicit_tool_grants(db: sqlite3.Connection) -> None:
    """Persist user-granted tool permissions as an immutable, hash-bound ledger."""
    db.execute("""CREATE TABLE IF NOT EXISTS tool_grant_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, grant_id TEXT NOT NULL, task_id TEXT NOT NULL,
        event_type TEXT NOT NULL, grant_json TEXT NOT NULL, grant_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(grant_id,event_type))""")
    db.execute("CREATE INDEX IF NOT EXISTS tool_grants_task ON tool_grant_events(task_id,grant_id,id)")
    db.execute("CREATE TRIGGER IF NOT EXISTS tool_grant_events_no_update BEFORE UPDATE ON tool_grant_events BEGIN SELECT RAISE(ABORT,'tool grant events are append-only'); END")
    db.execute("CREATE TRIGGER IF NOT EXISTS tool_grant_events_no_delete BEFORE DELETE ON tool_grant_events BEGIN SELECT RAISE(ABORT,'tool grant events are append-only'); END")


def _migration_7_production_persistence_and_job_control(db: sqlite3.Connection) -> None:
    """Add object references, durable control states, quotas and lifecycle ledgers."""
    for table, columns in {
        "sources": {"storage_ref": "TEXT"},
        "artifacts": {"storage_ref": "TEXT"},
        "project_sources": {"storage_ref": "TEXT"},
        "jobs": {
            "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
            "pause_requested": "INTEGER NOT NULL DEFAULT 0",
            "dead_lettered_at": "TEXT",
            "completed_at": "TEXT",
            "started_at": "TEXT",
            "max_runtime_seconds": "INTEGER NOT NULL DEFAULT 7200",
        },
    }.items():
        for column, definition in columns.items():
            _ensure_column(db, table, column, definition)

    db.execute("""CREATE TABLE IF NOT EXISTS object_records(
        object_id TEXT PRIMARY KEY, storage_key TEXT NOT NULL UNIQUE, tenant_id TEXT NOT NULL,
        owner_id TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT NOT NULL,
        size_bytes INTEGER NOT NULL, content_type TEXT NOT NULL, created_at TEXT NOT NULL,
        retention_until TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'ACTIVE',
        UNIQUE(tenant_id,owner_id,kind,sha256))""")
    db.execute("CREATE INDEX IF NOT EXISTS object_records_owner_kind ON object_records(tenant_id,owner_id,kind,status)")
    db.execute("CREATE INDEX IF NOT EXISTS object_records_retention ON object_records(status,retention_until)")
    db.execute("""CREATE TABLE IF NOT EXISTS job_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, task_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL, event_type TEXT NOT NULL, worker_id TEXT,
        lease_generation INTEGER, details_json TEXT NOT NULL, details_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS job_events_task ON job_events(task_id,created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS job_events_job ON job_events(job_id,id)")
    db.execute("""CREATE TABLE IF NOT EXISTS usage_limits(
        tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, resource TEXT NOT NULL,
        limit_value INTEGER NOT NULL, window_seconds INTEGER NOT NULL DEFAULT 86400,
        enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id,owner_id,resource))""")
    db.execute("""CREATE TABLE IF NOT EXISTS usage_counters(
        tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, resource TEXT NOT NULL,
        window_start TEXT NOT NULL, count_value INTEGER NOT NULL DEFAULT 0,
        cost_units INTEGER NOT NULL DEFAULT 0, bytes_used INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id,owner_id,resource,window_start))""")
    db.execute("CREATE INDEX IF NOT EXISTS usage_counters_lookup ON usage_counters(tenant_id,owner_id,resource,window_start)")
    db.execute("""CREATE TABLE IF NOT EXISTS worker_registry(
        worker_id TEXT PRIMARY KEY, hostname TEXT NOT NULL, process_id INTEGER NOT NULL,
        status TEXT NOT NULL, started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL,
        last_error TEXT, metadata_json TEXT NOT NULL DEFAULT '{}')""")
    db.execute("CREATE INDEX IF NOT EXISTS worker_registry_status ON worker_registry(status,heartbeat_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS data_exports(
        export_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        status TEXT NOT NULL, object_key TEXT, sha256 TEXT, size_bytes INTEGER,
        created_at TEXT NOT NULL, expires_at TEXT, error TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS data_exports_owner ON data_exports(tenant_id,owner_id,created_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS deletion_records(
        deletion_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        scope TEXT NOT NULL, status TEXT NOT NULL, requested_at TEXT NOT NULL,
        completed_at TEXT, retained_records_json TEXT NOT NULL DEFAULT '[]',
        result_sha256 TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS deletion_records_owner ON deletion_records(tenant_id,owner_id,requested_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS retention_policies(
        tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, resource TEXT NOT NULL,
        keep_days INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL, PRIMARY KEY(tenant_id,owner_id,resource))""")

    for table in ("job_events", "deletion_records"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")


def _migration_8_security_identity_and_privacy(db: sqlite3.Connection) -> None:
    """Add durable auth controls, tenant roles, sharing and security audit ledgers."""
    _ensure_column(db, "tasks", "visibility", "TEXT NOT NULL DEFAULT 'PRIVATE'")
    _ensure_column(db, "users", "password_changed_at", "TEXT")
    _ensure_column(db, "sessions", "last_seen_at", "TEXT")
    _ensure_column(db, "sessions", "user_agent_sha256", "TEXT")
    _ensure_column(db, "sessions", "client_ip_hash", "TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS sessions_active_user ON sessions(user_id,revoked_at,expires_at)")
    db.execute("CREATE INDEX IF NOT EXISTS tasks_tenant_visibility ON tasks(tenant_id,visibility,state)")
    db.execute("""CREATE TABLE IF NOT EXISTS auth_attempt_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, dimension TEXT NOT NULL, key_hash TEXT NOT NULL,
        result TEXT NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS auth_attempt_lookup ON auth_attempt_events(dimension,key_hash,created_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS password_recovery_codes(
        code_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, code_hash TEXT NOT NULL,
        created_at TEXT NOT NULL, used_at TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS recovery_codes_user ON password_recovery_codes(user_id,used_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS tenant_membership_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
        actor_id TEXT NOT NULL, event_type TEXT NOT NULL, role TEXT NOT NULL,
        payload_json TEXT NOT NULL, payload_sha256 TEXT NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS tenant_membership_events_tenant ON tenant_membership_events(tenant_id,id)")
    db.execute("""CREATE TABLE IF NOT EXISTS project_memberships(
        tenant_id TEXT NOT NULL, project_owner_id TEXT NOT NULL, project_ref TEXT NOT NULL,
        user_id TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL,
        granted_by TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(tenant_id,project_owner_id,project_ref,user_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS project_memberships_user ON project_memberships(user_id,tenant_id,status)")
    db.execute("""CREATE TABLE IF NOT EXISTS security_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, actor_id TEXT, event_type TEXT NOT NULL,
        target_type TEXT, target_id_hash TEXT, detail_json TEXT NOT NULL, detail_sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS security_events_tenant ON security_events(tenant_id,created_at)")
    for table in ("auth_attempt_events", "tenant_membership_events", "security_events"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_update BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")
        db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'{table} are append-only'); END")


def _migration_9_operational_observability(db: sqlite3.Connection) -> None:
    """Persist shared operator alerts and task/node/provider usage attribution."""
    db.execute("""CREATE TABLE IF NOT EXISTS operational_alerts(
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, severity TEXT NOT NULL,
        fingerprint TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL, acknowledged_at TEXT)""")
    db.execute("CREATE INDEX IF NOT EXISTS operational_alerts_created ON operational_alerts(created_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS usage_attributions(
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, task_id TEXT NOT NULL,
        node_id TEXT, provider TEXT NOT NULL, model TEXT, resource TEXT NOT NULL,
        amount INTEGER NOT NULL, unit TEXT NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS usage_attributions_owner_time ON usage_attributions(tenant_id,owner_id,created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS usage_attributions_task ON usage_attributions(task_id,node_id,provider)")
    db.execute("""CREATE TABLE IF NOT EXISTS task_budget_counters(
        task_id TEXT NOT NULL, resource TEXT NOT NULL, used_value REAL NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL, PRIMARY KEY(task_id,resource))""")


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "legacy_schema_compatibility", _migration_1_legacy_schema_compatibility),
    Migration(2, "canonical_tenancy_and_artifact_lineage", _migration_2_canonical_tenancy_and_artifact_lineage),
    Migration(3, "typed_execution_and_assurance_records", _migration_3_execution_and_assurance_records),
    Migration(4, "canonical_tool_action_ledger", _migration_4_canonical_tool_action_ledger),
    Migration(5, "tool_registry_idempotency_and_limits", _migration_5_tool_registry_idempotency_and_limits),
    Migration(6, "explicit_user_tool_grants", _migration_6_explicit_tool_grants),
    Migration(7, "production_persistence_and_job_control", _migration_7_production_persistence_and_job_control),
    Migration(8, "security_identity_and_privacy", _migration_8_security_identity_and_privacy),
    Migration(9, "operational_observability_and_usage_attribution", _migration_9_operational_observability),
)


def apply_migrations(db: sqlite3.Connection) -> int:
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY,name TEXT NOT NULL,checksum TEXT NOT NULL,applied_at TEXT NOT NULL)")
    latest_supported = max((m.version for m in MIGRATIONS), default=0)
    current = int(db.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0])
    if current > latest_supported:
        raise SchemaVersionError(f"database schema version {current} is newer than this Probatum build supports ({latest_supported})")
    registered = {m.version: m for m in MIGRATIONS}
    for row in db.execute("SELECT version,name,checksum FROM schema_migrations").fetchall():
        migration = registered.get(int(row[0]))
        if migration is None or row[1] != migration.name or row[2] != migration.checksum:
            raise SchemaVersionError(f"database migration history is incompatible at version {row[0]}")
    for migration in MIGRATIONS:
        seen = db.execute("SELECT checksum FROM schema_migrations WHERE version=?", (migration.version,)).fetchone()
        if seen:
            continue
        try:
            db.execute("BEGIN IMMEDIATE")
            migration.upgrade(db)
            db.execute("INSERT INTO schema_migrations(version,name,checksum,applied_at) VALUES(?,?,?,?)",
                       (migration.version, migration.name, migration.checksum, datetime.now(timezone.utc).isoformat()))
            db.commit()
        except Exception:
            db.rollback()
            raise
    return latest_supported
