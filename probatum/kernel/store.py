"""Durable task store with SQLite local and PostgreSQL production adapters."""
import hashlib
import uuid
import json
import io
import zipfile
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from probatum.contracts.domain import (
    ArtifactRecord, Clarification, HumanReview, JobRecord, MemoryRecord, SkillManifest, SourceRecord, TaskAggregateUpdate,
    TaskEvent, TaskPayload, TaskRecord, TenantRecord, UserRecord, WorkerLease, Ownership, ToolAction,
    VerificationResult, EvaluationResult, AuditResult, ToolGrant,
    NodeExecutionResult, CheckResult,
)
from probatum.kernel.migrations import apply_migrations
from probatum.security.secrets import redact_mapping

SQL = """
CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, original TEXT NOT NULL,
  state TEXT NOT NULL, version INTEGER NOT NULL, data TEXT NOT NULL, owner_id TEXT NOT NULL DEFAULT 'local-user');
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, task_id TEXT, version INTEGER,
  state TEXT, reason TEXT, data TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TRIGGER IF NOT EXISTS keep_original BEFORE UPDATE OF original ON tasks
  BEGIN SELECT RAISE(ABORT, 'original request is immutable'); END;
CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, ref TEXT,
  sha256 TEXT, text TEXT, trust TEXT, status TEXT, flags TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP,
  metadata_json TEXT NOT NULL DEFAULT '{}', UNIQUE(task_id, sha256));
CREATE TABLE IF NOT EXISTS artifacts(id INTEGER PRIMARY KEY, task_id TEXT, node_id TEXT, kind TEXT,
  version INTEGER, sha256 TEXT, content TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS skills(id TEXT PRIMARY KEY, task_id TEXT, name TEXT, status TEXT, manifest TEXT,
  at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS searches(task_id TEXT, query TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS audit_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, sequence INTEGER NOT NULL,
  event_type TEXT NOT NULL, actor_type TEXT NOT NULL, actor_id TEXT NOT NULL,
  payload TEXT NOT NULL, previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL,
  at TEXT NOT NULL, UNIQUE(task_id, sequence));
CREATE INDEX IF NOT EXISTS audit_events_task_seq ON audit_events(task_id, sequence);
CREATE TABLE IF NOT EXISTS memories(
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, scope TEXT NOT NULL, label TEXT NOT NULL,
  content TEXT NOT NULL, tags TEXT NOT NULL, status TEXT NOT NULL,
  source_task_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  last_verified_at TEXT, expires_at TEXT, version INTEGER NOT NULL DEFAULT 1,
  scope_ref TEXT, provenance_json TEXT NOT NULL DEFAULT '{}',
  freshness_ttl_days INTEGER);
CREATE INDEX IF NOT EXISTS memories_owner_scope_status ON memories(owner_id, scope, status);
CREATE TABLE IF NOT EXISTS memory_embeddings(
  memory_id TEXT NOT NULL, memory_version INTEGER NOT NULL, provider TEXT NOT NULL,
  dimensions INTEGER NOT NULL, vector_json TEXT NOT NULL, content_sha256 TEXT NOT NULL,
  embedded_at TEXT NOT NULL, PRIMARY KEY(memory_id,memory_version,provider));
CREATE INDEX IF NOT EXISTS memory_embeddings_provider ON memory_embeddings(provider,memory_version);
CREATE TABLE IF NOT EXISTS memory_conflicts(
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, new_memory_id TEXT NOT NULL,
  existing_memory_id TEXT NOT NULL, new_memory_version INTEGER NOT NULL,
  existing_memory_version INTEGER NOT NULL, new_snapshot_json TEXT NOT NULL,
  existing_snapshot_json TEXT NOT NULL, relation TEXT NOT NULL, status TEXT NOT NULL,
  similarity REAL, rationale TEXT NOT NULL DEFAULT '', model_identity TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT,
  UNIQUE(owner_id,new_memory_id,existing_memory_id,new_memory_version,existing_memory_version));
CREATE INDEX IF NOT EXISTS memory_conflicts_owner_status ON memory_conflicts(owner_id,status,created_at);
CREATE TABLE IF NOT EXISTS users(
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE, salt TEXT NOT NULL, password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ACTIVE');
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, token_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT);
CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id, created_at);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  idempotency_key TEXT NOT NULL UNIQUE, worker_id TEXT, lease_until TEXT, error TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}', lease_token TEXT,
  lease_generation INTEGER NOT NULL DEFAULT 0, heartbeat_at TEXT,
  run_after TEXT, max_attempts INTEGER NOT NULL DEFAULT 5);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs(status, created_at);
CREATE TABLE IF NOT EXISTS operational_alerts(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, severity TEXT NOT NULL,
  fingerprint TEXT NOT NULL, details_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL, acknowledged_at TEXT);
CREATE INDEX IF NOT EXISTS operational_alerts_created ON operational_alerts(created_at);
CREATE TABLE IF NOT EXISTS usage_attributions(
  id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, task_id TEXT NOT NULL,
  node_id TEXT, provider TEXT NOT NULL, model TEXT, resource TEXT NOT NULL,
  amount INTEGER NOT NULL, unit TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS usage_attributions_owner_time ON usage_attributions(tenant_id,owner_id,created_at);
CREATE INDEX IF NOT EXISTS usage_attributions_task ON usage_attributions(task_id,node_id,provider);
CREATE TABLE IF NOT EXISTS task_budget_counters(
  task_id TEXT NOT NULL, resource TEXT NOT NULL, used_value REAL NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL, PRIMARY KEY(task_id,resource));
CREATE TABLE IF NOT EXISTS skill_versions(
  skill_id TEXT NOT NULL, version INTEGER NOT NULL, manifest TEXT NOT NULL,
  status TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(skill_id, version));
CREATE TABLE IF NOT EXISTS review_requests(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, owner_id TEXT NOT NULL,
  review_type TEXT NOT NULL, status TEXT NOT NULL, title TEXT NOT NULL,
  instructions TEXT NOT NULL, snapshot_json TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL,
  idempotency_key TEXT NOT NULL, task_version INTEGER NOT NULL DEFAULT 0,
  contract_version INTEGER, plan_id TEXT, artifact_id INTEGER,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, resolved_at TEXT,
  resolved_by TEXT, decision TEXT, comment TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  UNIQUE(owner_id, task_id, idempotency_key));
CREATE INDEX IF NOT EXISTS review_requests_owner_status ON review_requests(owner_id,status,created_at);
CREATE INDEX IF NOT EXISTS review_requests_task_status ON review_requests(task_id,status,created_at);
CREATE TABLE IF NOT EXISTS task_controls(
  task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, pause_requested INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL DEFAULT 'Execution checkpoint review',
  instructions TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '',
  requested_at TEXT, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS task_controls_owner_pause ON task_controls(owner_id,pause_requested);
CREATE TABLE IF NOT EXISTS project_sources(
  id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, project_ref TEXT NOT NULL,
  kind TEXT NOT NULL, ref TEXT NOT NULL, sha256 TEXT NOT NULL, text TEXT NOT NULL,
  trust TEXT NOT NULL, status TEXT NOT NULL, flags TEXT NOT NULL DEFAULT '[]',
  metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
  UNIQUE(owner_id,project_ref,sha256));
CREATE INDEX IF NOT EXISTS project_sources_owner_project ON project_sources(owner_id,project_ref,created_at);
CREATE TABLE IF NOT EXISTS source_embeddings(
  source_key TEXT PRIMARY KEY, source_sha256 TEXT NOT NULL, provider TEXT NOT NULL,
  dimensions INTEGER NOT NULL, vector_json TEXT NOT NULL, embedded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_revocations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, source_task_id TEXT NOT NULL,
  source_source_id INTEGER NOT NULL, source_sha256 TEXT NOT NULL, reason_sha256 TEXT NOT NULL,
  revoked_at TEXT NOT NULL, derived_copy_count INTEGER NOT NULL DEFAULT 0,
  UNIQUE(owner_id,source_task_id,source_source_id));
CREATE INDEX IF NOT EXISTS source_revocations_owner ON source_revocations(owner_id,revoked_at);
CREATE TABLE IF NOT EXISTS project_source_revocations(
  id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, project_ref TEXT NOT NULL,
  project_source_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, reason_sha256 TEXT NOT NULL,
  revoked_at TEXT NOT NULL, derived_copy_count INTEGER NOT NULL DEFAULT 0,
  UNIQUE(owner_id,project_ref,project_source_id));
CREATE INDEX IF NOT EXISTS project_source_revocations_owner ON project_source_revocations(owner_id,revoked_at);
"""


class Conflict(Exception):
    pass


class StorageLimitExceeded(Exception):
    pass


MAX_PROJECT_SOURCE_COUNT = 500
MAX_PROJECT_SOURCE_BYTES = 100 * 1024 * 1024


def _default_usage_limits() -> dict[str, tuple[int, int]]:
    """Platform hard ceilings, measured per owner/tenant and rolling window."""
    env = __import__("os").environ
    return {
        "job_enqueues": (max(1, int(env.get("PROBATUM_MAX_USER_JOB_ENQUEUES", "10000"))), 86400),
        "model_calls": (max(1, int(env.get("PROBATUM_MAX_USER_MODEL_CALLS", "1000"))), 86400),
        "model_tokens": (max(1, int(env.get("PROBATUM_MAX_USER_MODEL_TOKENS", "2000000"))), 86400),
        "storage_bytes": (max(1, int(env.get("PROBATUM_MAX_USER_STORAGE_INGEST_BYTES", str(1024 * 1024 * 1024)))), 86400),
        "provider_cost": (max(1, int(env.get("PROBATUM_MAX_USER_PROVIDER_COST_MICROUNITS", "1000000000"))), 86400),
        "tool_cost": (max(1, int(env.get("PROBATUM_MAX_USER_TOOL_COST_UNITS", "100000"))), 86400),
        "retrieval_units": (max(1, int(env.get("PROBATUM_MAX_USER_RETRIEVAL_UNITS", "10000"))), 86400),
    }


class Store:
    def __init__(self, path: str):
        self._memory_mode = str(path) == ":memory:"
        self.path = f"file:probatum-{uuid.uuid4().hex}?mode=memory&cache=shared" if self._memory_mode else path
        self._memory_keeper = sqlite3.connect(self.path, uri=True, check_same_thread=False) if self._memory_mode else None
        self.backend = "postgresql" if str(path).startswith(("postgres://", "postgresql://")) else "sqlite"
        production = __import__("os").environ.get("PROBATUM_ENV", __import__("os").environ.get("ENVIRONMENT", "")).strip().lower() == "production"
        if production and self.backend == "postgresql":
            from urllib.parse import parse_qs, urlsplit
            sslmode = (parse_qs(urlsplit(str(path)).query).get("sslmode") or [""])[0].lower()
            if sslmode not in {"require", "verify-ca", "verify-full"}:
                raise RuntimeError("production PostgreSQL connections require sslmode=require or stronger")
        self.object_store = None
        from probatum.storage.factory import object_store_from_env
        # Validate object-storage requirements before applying any DB migrations.
        self.object_store = object_store_from_env(required=self.backend == "postgresql")
        if self.backend == "postgresql":
            from probatum.kernel.postgres import PostgresConnection
            self._postgres_connection_class = PostgresConnection
            with closing(self._connect()) as db:
                # Serialize startup DDL/migrations across API and worker processes.
                db.execute("SELECT pg_advisory_lock(1330662992, 20)")
                db.executescript(SQL)
                self._schema_version = apply_migrations(db)
                db.execute("SELECT pg_advisory_unlock(1330662992, 20)")
                db.commit()
        else:
            with closing(self._connect()) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(SQL)
                self._schema_version = apply_migrations(db)

    def _connect(self):
        if self.backend == "postgresql":
            return self._postgres_connection_class(self.path)
        return sqlite3.connect(self.path, timeout=30, uri=self._memory_mode)

    @property
    def object_inline_limit(self) -> int:
        return max(16_384, min(int(__import__("os").environ.get("PROBATUM_DB_INLINE_LIMIT", "262144")), 8 * 1024 * 1024))

    @staticmethod
    def _persist_object_record(db, record) -> None:
        if not record:
            return
        db.execute("INSERT OR IGNORE INTO object_records(object_id,storage_key,tenant_id,owner_id,kind,sha256,size_bytes,content_type,created_at,retention_until,metadata_json,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,'ACTIVE')",
            (record.object_id, record.key, record.tenant_id, record.owner_id, record.kind,
             record.sha256, record.size_bytes, record.content_type, record.created_at,
             record.retention_until, json.dumps(record.metadata, sort_keys=True)))

    def _store_large_payload(self, tenant_id: str, owner_id: str, kind: str, data: bytes,
                             content_type: str, metadata: dict | None = None):
        if not self.object_store or len(data) <= self.object_inline_limit:
            return None
        return self.object_store.put(tenant_id, owner_id, kind, data,
                                     content_type=content_type, metadata=metadata or {})

    def _load_object_payload(self, storage_ref: str | None, tenant_id: str, owner_id: str) -> bytes | None:
        if not storage_ref:
            return None
        if not self.object_store:
            raise RuntimeError("record references object storage but no object store is configured")
        return self.object_store.get(storage_ref, tenant_id, owner_id)

    @staticmethod
    def _ensure_tenant(db, owner_id: str) -> str:
        tenant_id = f"tenant:{owner_id}"
        now = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT OR IGNORE INTO tenants(id,display_name,status,created_at) VALUES(?,?,?,?)",
                   (tenant_id, "Local workspace" if owner_id == "local-user" else owner_id, "ACTIVE", now))
        db.execute("INSERT OR IGNORE INTO tenant_memberships(tenant_id,user_id,role,status,created_at) VALUES(?,?,?,?,?)",
                   (tenant_id, owner_id, "OWNER", "ACTIVE", now))
        return tenant_id

    def schema_version(self) -> int:
        return int(self._schema_version)

    @contextmanager
    def transaction(self, *, immediate: bool = True):
        """Expose an explicit transaction boundary for multi-repository operations."""
        with closing(self._connect()) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    ROLE_RANK = {"VIEWER": 10, "MEMBER": 20, "ADMIN": 30, "OWNER": 40}

    def authorize_task(self, task_id: str, user_id: str, minimum_role: str = "VIEWER") -> dict:
        """Repository-level task authorization; identifiers alone never confer access."""
        if minimum_role not in self.ROLE_RANK:
            raise ValueError("unsupported minimum role")
        with closing(self._connect()) as db:
            row = db.execute("SELECT t.id,t.owner_id,t.tenant_id,t.visibility,t.state,t.version "
                "FROM tasks t LEFT JOIN tenant_memberships m ON m.tenant_id=t.tenant_id AND m.user_id=? AND m.status='ACTIVE' "
                "LEFT JOIN tenants n ON n.id=t.tenant_id "
                "WHERE t.id=? AND n.status='ACTIVE' AND "
                "(t.owner_id=? OR (t.visibility='TENANT_SHARED' AND m.user_id IS NOT NULL))",
                (user_id, task_id, user_id)).fetchone()
        if not row:
            raise KeyError(task_id)
        if row[1] == user_id:
            role = "OWNER"
        else:
            with closing(self._connect()) as db:
                membership = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'",
                                         (row[2], user_id)).fetchone()
            role = str(membership[0]) if membership else ""
        if self.ROLE_RANK.get(role, 0) < self.ROLE_RANK[minimum_role]:
            raise PermissionError("the current workspace role does not permit this task operation")
        return {"task_id": row[0], "owner_id": row[1], "tenant_id": row[2],
                "visibility": row[3], "state": row[4], "version": row[5], "role": role}

    def get_task(self, task_id: str, owner_id: str | None = None) -> TaskRecord:
        """Canonical task read. With an actor ID, private/shared policy is enforced in SQL."""
        with closing(self._connect()) as db:
            if owner_id is None:
                row = db.execute("SELECT original,state,version,data,owner_id,tenant_id,visibility FROM tasks WHERE id=?", (task_id,)).fetchone()
            else:
                access = self.authorize_task(task_id, owner_id, "VIEWER")
                row = db.execute("SELECT original,state,version,data,owner_id,tenant_id,visibility FROM tasks WHERE id=? AND tenant_id=?",
                                 (task_id, access["tenant_id"])).fetchone()
        if not row:
            raise KeyError(task_id)
        payload = json.loads(row[3] or "{}")
        merged = {**payload, "task_id": task_id, "original_request": row[0], "state": row[1],
                  "version": row[2], "owner_id": row[4], "tenant_id": row[5] or f"tenant:{row[4]}",
                  "visibility": row[6] or "PRIVATE"}
        return TaskRecord.model_validate(merged)

    def set_task_visibility(self, task_id: str, actor_id: str, visibility: str) -> dict:
        if visibility not in {"PRIVATE", "TENANT_SHARED"}:
            raise ValueError("visibility must be PRIVATE or TENANT_SHARED")
        access = self.authorize_task(task_id, actor_id, "ADMIN")
        if access["role"] not in {"OWNER", "ADMIN"}:
            raise PermissionError("only workspace owners or admins can change task sharing")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE tasks SET visibility=? WHERE id=? AND tenant_id=?", (visibility, task_id, access["tenant_id"]))
                self._append_event_db(db, task_id, "TASK_VISIBILITY_CHANGED", "USER", actor_id,
                                      {"visibility": visibility, "tenant_id": access["tenant_id"]})
                self._record_security_event_db(db, access["tenant_id"], actor_id, "TASK_VISIBILITY_CHANGED",
                                               "task", task_id, {"visibility": visibility})
                db.commit()
            except Exception:
                db.rollback(); raise
        return {"task_id": task_id, "visibility": visibility, "updated_at": now}

    def get(self, task_id: str, owner_id: str | None = None) -> dict:
        return self.get_task(task_id, owner_id).model_dump(mode="json")

    def list_tasks_for_user(self, user_id: str, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        with closing(self._connect()) as db:
            rows = db.execute("SELECT t.id,t.original,t.state,t.version,t.owner_id,t.tenant_id,t.visibility FROM tasks t "
                "JOIN tenant_memberships m ON m.tenant_id=t.tenant_id AND m.user_id=? AND m.status='ACTIVE' "
                "JOIN tenants n ON n.id=t.tenant_id AND n.status='ACTIVE' "
                "WHERE t.owner_id=? OR t.visibility='TENANT_SHARED' ORDER BY (SELECT MIN(e.seq) FROM events e WHERE e.task_id=t.id) DESC LIMIT ?",
                (user_id, user_id, limit)).fetchall()
        return [{"task_id": r[0], "original_request": r[1], "state": r[2], "version": r[3],
                 "owner_id": r[4], "tenant_id": r[5], "visibility": r[6] or "PRIVATE",
                 "role": "OWNER" if r[4] == user_id else self.task_role(r[5], user_id)} for r in rows]

    def task_role(self, tenant_id: str, user_id: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'",
                             (tenant_id, user_id)).fetchone()
        return str(row[0]) if row else None

    def create(self, task_id: str, original: str, owner_id: str = "local-user") -> None:
        if not original or not original.strip():
            raise ValueError("original request cannot be empty")
        tenant_id = f"tenant:{owner_id}"
        Ownership(tenant_id=tenant_id, owner_user_id=owner_id)
        now = datetime.now(timezone.utc).isoformat()
        initial = TaskRecord(task_id=task_id, original_request=original, state="GATEWAY_RECORDED",
                             version=1, owner_id=owner_id, tenant_id=tenant_id)
        payload = {"schema_version": "1.0", "tenant_id": tenant_id}
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                tenant_id = self._ensure_tenant(db, owner_id)
                db.execute("INSERT INTO tasks(id,original,state,version,data,owner_id,tenant_id,visibility) VALUES(?,?,?,?,?,?,?,'PRIVATE')",
                           (task_id, original, "GATEWAY_RECORDED", 1, json.dumps(payload), owner_id, tenant_id))
                db.execute("INSERT INTO events(task_id,version,state,reason,data) VALUES(?,1,?,?,?)",
                           (task_id, "GATEWAY_RECORDED", "request received", json.dumps(payload)))
                self._append_event_db(db, task_id, "TASK_CREATED", "USER", owner_id,
                                      {"state": "GATEWAY_RECORDED", "tenant_id": tenant_id,
                                       "original_request_sha256": hashlib.sha256(original.encode()).hexdigest()})
                db.commit()
            except Exception:
                db.rollback()
                raise
        # Validate the persisted representation through the canonical aggregate.
        self.get_task(task_id)

    def update_task(self, update: TaskAggregateUpdate) -> TaskRecord:
        """Typed aggregate update with optimistic concurrency and lossless extension merge."""
        update = TaskAggregateUpdate.model_validate(update)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT original,owner_id,tenant_id,version,data FROM tasks WHERE id=?",
                                 (update.task_id,)).fetchone()
                if not row:
                    raise KeyError(update.task_id)
                original, owner_id, tenant_id, version, current_raw = row
                if int(version) != update.expected_version:
                    raise Conflict("task changed; reload it")
                current = json.loads(current_raw or "{}")
                incoming = update.payload.model_dump(mode="json", exclude_unset=True)
                merged = {**current, **incoming, "tenant_id": tenant_id or f"tenant:{owner_id}"}
                payload_model = TaskPayload.model_validate(merged)
                payload = payload_model.model_dump(mode="json", exclude_unset=True)
                aggregate = TaskRecord.model_validate({**payload, "task_id": update.task_id,
                    "original_request": original, "state": update.state,
                    "version": int(version) + 1, "owner_id": owner_id,
                    "tenant_id": tenant_id or f"tenant:{owner_id}"})
                stored_payload = {k: v for k, v in aggregate.model_dump(mode="json").items()
                                  if k not in {"task_id", "original_request", "state", "version", "owner_id"}}
                blob = json.dumps(stored_payload, sort_keys=True, separators=(",", ":"))
                done = db.execute("UPDATE tasks SET state=?,version=version+1,data=? WHERE id=? AND version=?",
                                  (update.state, blob, update.task_id, update.expected_version)).rowcount
                if not done:
                    raise Conflict("task changed; reload it")
                db.execute("INSERT INTO events(task_id,version,state,reason,data) VALUES(?,?,?,?,?)",
                           (update.task_id, update.expected_version + 1, update.state, update.reason, blob))
                self._append_event_db(db, update.task_id, "TASK_STATE_CHANGED", "SYSTEM", "probatum",
                    {"state": update.state, "reason": update.reason, "version": update.expected_version + 1,
                     "payload_sha256": hashlib.sha256(blob.encode()).hexdigest()})
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get_task(update.task_id)

    def save(self, task_id: str, expected: int, state: str, data: dict, reason: str) -> None:
        """Backward-compatible serializer; all writes pass through TaskAggregateUpdate."""
        payload = TaskPayload.model_validate(data)
        update = TaskAggregateUpdate(task_id=task_id, expected_version=expected, state=state,
                                     payload=payload, reason=reason)
        self.update_task(update)

    def add_source(self, task_id, kind, ref, sha, text, trust, status, flags, metadata: dict | None = None) -> bool:
        """Persist a source only after validating its canonical, hash-bound record."""
        metadata = dict(metadata or {})
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            task = db.execute("SELECT tenant_id,owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise KeyError(task_id)
            object_record = self._store_large_payload(str(task[0]), str(task[1]), "source",
                text.encode("utf-8"), "text/plain; charset=utf-8", {"task_id": task_id, "source_ref": ref})
            if object_record:
                metadata["object_storage"] = {"key": object_record.key, "sha256": object_record.sha256,
                    "size_bytes": object_record.size_bytes, "object_id": object_record.object_id}
            stored_text = "" if object_record else text
            record = SourceRecord(task_id=task_id, tenant_id=task[0], owner_user_id=task[1], kind=kind, ref=ref, sha256=sha,
                                  trust_class=trust, extraction_status=status, flags=flags or [],
                                  retrieved_at=now, published_at=metadata.get("published_at"),
                                  source_version=metadata.get("source_version"), chars=len(text), metadata=metadata)
            record.model_dump(mode="json")  # make validation an explicit persistence precondition
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute("INSERT OR IGNORE INTO sources(task_id,kind,ref,sha256,text,trust,status,flags,metadata_json,tenant_id,storage_ref)"
                                 " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                 (task_id, kind, ref, sha, stored_text, trust, status, json.dumps(flags or []),
                                  json.dumps(metadata, sort_keys=True), task[0], object_record.key if object_record else None))
                if object_record and cur.rowcount == 1:
                    self._persist_object_record(db, object_record)
                added = cur.rowcount == 1
                if added:
                    self._consume_usage_db(db, str(task[0]), str(task[1]), "storage_bytes", bytes_used=len(text.encode("utf-8")))
                    self._append_event_db(db, task_id, "SOURCE_SNAPSHOTTED", "SYSTEM", "context",
                        {"source": record.model_dump(mode="json", exclude={"text"}), "text_chars": len(text)})
                db.commit()
            except Exception:
                db.rollback()
                raise
        return added

    def sources(self, task_id: str, with_text: bool = False) -> list[dict]:
        cols = "id,task_id,tenant_id,kind,ref,sha256,trust,status,flags,at,length(text),metadata_json,storage_ref" + (",text" if with_text else "")
        keys = ["source_id", "task_id", "tenant_id", "kind", "ref", "sha256", "trust_class", "extraction_status",
                "flags", "retrieved_at", "chars", "metadata", "storage_ref"] + (["text"] if with_text else [])
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {cols} FROM sources WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
            owner = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        owner_user_id = owner[0] if owner else None
        out = []
        for row in rows:
            item = dict(zip(keys, row))
            item["flags"] = json.loads(item["flags"] or "[]")
            item["metadata"] = json.loads(item.get("metadata") or "{}")
            item["published_at"] = item["metadata"].get("published_at")
            item["source_version"] = item["metadata"].get("source_version")
            item["owner_user_id"] = owner_user_id
            if with_text and item.get("storage_ref") and item.get("extraction_status") != "REVOKED":
                item["text"] = self._load_object_payload(item["storage_ref"], str(item["tenant_id"]), str(owner_user_id)).decode("utf-8")
            item.pop("storage_ref", None)
            out.append(SourceRecord.model_validate(item).model_dump(mode="json", exclude_none=True))
        return out

    def source_records(self, task_id: str, with_text: bool = False) -> list[SourceRecord]:
        return [SourceRecord.model_validate(item) for item in self.sources(task_id, with_text=with_text)]

    def revoke_task_source(self, task_id: str, source_id: int, owner_id: str, reason: str = "") -> dict:
        """Revoke one task source and recursively redact all explicit history copies.

        Source contents are removed from the original row and every derived
        TASK_HISTORY snapshot owned by the same account. Hashes and revocation
        events remain as tombstones. Previously generated artifacts are retained
        as historical outputs and are flagged to users for reassessment.
        """
        now = datetime.now(timezone.utc).isoformat()
        reason_digest = hashlib.sha256((reason or "").encode("utf-8")).hexdigest()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                original = db.execute(
                    "SELECT s.id,s.task_id,s.kind,s.ref,s.sha256,s.status,s.flags,s.metadata_json "
                    "FROM sources s JOIN tasks t ON t.id=s.task_id WHERE s.id=? AND s.task_id=? AND t.owner_id=?",
                    (int(source_id), task_id, owner_id)).fetchone()
                if not original:
                    raise KeyError(source_id)
                source_db_id, source_task_id, source_kind, source_ref, source_sha, source_status, source_flags, source_meta = original
                objects_to_delete: list[tuple[str, str, str]] = []
                existing = db.execute(
                    "SELECT revoked_at,derived_copy_count,reason_sha256 FROM source_revocations "
                    "WHERE owner_id=? AND source_task_id=? AND source_source_id=?",
                    (owner_id, source_task_id, int(source_id))).fetchone()
                if existing:
                    db.commit()
                    return {"revoked": True, "already_revoked": True, "task_id": task_id,
                            "source_id": int(source_id), "source_sha256": source_sha,
                            "revoked_at": existing[0], "derived_copy_count": int(existing[1]),
                            "reason_sha256": existing[2], "affected_tasks": []}

                # Read only rows belonging to this account. The provenance edges
                # are followed recursively so a task-history snapshot that was
                # itself copied into another task is also revoked.
                # Copies may sit in another account's task (shared-task reuse), so
                # provenance is followed across all owners.
                rows = db.execute(
                    "SELECT s.id,s.task_id,s.kind,s.sha256,s.status,s.flags,s.metadata_json,s.storage_ref "
                    "FROM sources s").fetchall()
                by_id = {(str(row[1]), int(row[0])): row for row in rows}
                queue = [(str(source_task_id), int(source_db_id), str(source_sha), True)]
                visited: set[tuple[str, int]] = set()
                affected: list[dict] = []
                while queue:
                    origin_task, origin_source_id, origin_sha, is_root = queue.pop(0)
                    key = (origin_task, origin_source_id)
                    if key in visited:
                        continue
                    visited.add(key)
                    for row in rows:
                        row_id, target_task, kind, row_sha, row_status, row_flags, meta_raw, row_storage_ref = row
                        if kind != "task_history_snapshot" or (str(target_task), int(row_id)) in visited:
                            continue
                        try:
                            metadata = json.loads(meta_raw or "{}")
                        except (TypeError, json.JSONDecodeError):
                            continue
                        provenance = metadata.get("source_provenance") or {}
                        try:
                            edge_task = str(provenance.get("source_task_id") or "")
                            edge_source_id = int(provenance.get("source_task_source_id"))
                        except (TypeError, ValueError):
                            continue
                        if edge_task == origin_task and edge_source_id == origin_source_id:
                            target_key = (str(target_task), int(row_id))
                            queue.append((str(target_task), int(row_id), str(row_sha), False))
                            affected.append({"task_id": str(target_task), "source_id": int(row_id),
                                             "source_sha256": str(row_sha), "origin_task_id": origin_task,
                                             "origin_source_id": origin_source_id})

                # Tombstone the root and every descendant. Content hashes are
                # retained for provenance; empty text can no longer be retrieved.
                all_redactions = [{"task_id": str(source_task_id), "source_id": int(source_db_id),
                                   "source_sha256": str(source_sha), "origin_task_id": str(source_task_id),
                                   "origin_source_id": int(source_db_id)}] + affected
                for item in all_redactions:
                    row = by_id.get((item["task_id"], item["source_id"]))
                    if not row:
                        continue
                    _, target_task, _, _, _, flags_raw, meta_raw, row_storage_ref = row
                    try:
                        metadata = json.loads(meta_raw or "{}")
                    except (TypeError, json.JSONDecodeError):
                        metadata = {}
                    flags = json.loads(flags_raw or "[]")
                    if "source_revoked" not in flags:
                        flags.append("source_revoked")
                    object_key = (metadata.get("object_storage") or {}).get("key")
                    if object_key:
                        holder, tenant_ref = self._task_holder_db(db, target_task)
                        objects_to_delete.append((str(object_key), tenant_ref, holder))
                        db.execute("UPDATE object_records SET status='DELETION_PENDING' WHERE storage_key=? AND owner_id=?", (object_key, holder))
                    metadata["source_revocation"] = {
                        "revoked_at": now, "original_sha256": item["source_sha256"],
                        "root_source_task_id": str(source_task_id), "root_source_source_id": int(source_db_id),
                        "reason_sha256": reason_digest,
                    }
                    db.execute("UPDATE sources SET text='',status='REVOKED',flags=?,metadata_json=? WHERE id=? AND task_id=?",
                               (json.dumps(flags), json.dumps(metadata, sort_keys=True), item["source_id"], target_task))
                    db.execute("DELETE FROM source_embeddings WHERE source_key IN (?,?)",
                               (f"TASK:{target_task}:{item['source_id']}", f"HISTORY:{target_task}:{item['source_id']}"))
                    if item["task_id"] != str(source_task_id) or item["source_id"] != int(source_db_id):
                        self._append_event_db(db, str(target_task), "HISTORICAL_SOURCE_COPY_REVOKED", "SYSTEM", "source_revocation",
                            {"source_task_id": str(source_task_id), "source_source_id": int(source_db_id),
                             "source_sha256": str(source_sha), "target_source_id": item["source_id"],
                             "target_source_sha256": item["source_sha256"], "reason_sha256": reason_digest})
                # Also remove the source-level/history vectors for the root edge.
                db.execute("DELETE FROM source_embeddings WHERE source_key IN (?,?)",
                           (f"TASK:{source_task_id}:{source_db_id}", f"HISTORY:{source_task_id}:{source_db_id}"))
                db.execute("INSERT INTO source_revocations(owner_id,source_task_id,source_source_id,source_sha256,reason_sha256,revoked_at,derived_copy_count) "
                           "VALUES(?,?,?,?,?,?,?)",
                           (owner_id, str(source_task_id), int(source_db_id), str(source_sha), reason_digest, now, len(affected)))
                self._append_event_db(db, str(source_task_id), "SOURCE_REVOKED", "USER", owner_id,
                    {"source_id": int(source_db_id), "source_kind": source_kind, "source_ref": source_ref,
                     "source_sha256": str(source_sha), "derived_copy_count": len(affected),
                     "reason_sha256": reason_digest})
                db.commit()
                if self.object_store:
                    for key, tenant_ref, object_owner in set(objects_to_delete):
                        try:
                            self.object_store.delete(key, tenant_ref, object_owner)
                            with closing(self._connect()) as cleanup_db, cleanup_db:
                                cleanup_db.execute("UPDATE object_records SET status='DELETED' WHERE storage_key=? AND owner_id=?", (key, object_owner))
                        except Exception: pass  # object tombstone blocks API access; reconciliation can retry physical deletion.
                return {"revoked": True, "already_revoked": False, "task_id": str(source_task_id),
                        "source_id": int(source_db_id), "source_sha256": str(source_sha),
                        "revoked_at": now, "derived_copy_count": len(affected),
                        "reason_sha256": reason_digest,
                        "affected_tasks": sorted({x["task_id"] for x in affected})}
            except Exception:
                db.rollback()
                raise

    def source_revocations_for_task(self, task_id: str) -> list[dict]:
        """Return audit events that explain why saved source context was revoked."""
        return [event for event in self.audit_events(task_id)
                if event["event_type"] in {"SOURCE_REVOKED", "HISTORICAL_SOURCE_COPY_REVOKED", "PROJECT_SOURCE_COPY_REVOKED"}]

    def log_search(self, task_id: str, query: str) -> int:
        """Record a privacy-preserving query fingerprint and return the task count."""
        query_ref = "sha256:" + hashlib.sha256(str(query).encode("utf-8", errors="replace")).hexdigest()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO searches(task_id,query) VALUES(?,?)", (task_id, query_ref))
            return db.execute("SELECT count(*) FROM searches WHERE task_id=?", (task_id,)).fetchone()[0]

    def add_artifact(self, task_id: str, node_id: str, kind: str, content: str, *,
                     producer_capability_id: str = "system", producer_capability_version: str = "1.0",
                     input_artifact_ids: list[int | str] | None = None,
                     source_refs: list[int | str] | None = None,
                     content_schema_version: str = "1.0") -> int:
        return self._add_artifact_inner(task_id, node_id, kind, content,
            producer_capability_id=producer_capability_id, producer_capability_version=producer_capability_version,
            input_artifact_ids=input_artifact_ids, source_refs=source_refs,
            content_schema_version=content_schema_version)

    def _add_artifact_inner(self, task_id: str, node_id: str, kind: str, content: str, *,
                     producer_capability_id: str = "system", producer_capability_version: str = "1.0",
                     input_artifact_ids: list[int | str] | None = None,
                     source_refs: list[int | str] | None = None,
                     content_schema_version: str = "1.0") -> int:
        """Append one immutable, hash-bound artifact with exact producer lineage."""
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        input_artifact_ids, source_refs = list(input_artifact_ids or []), list(source_refs or [])
        with closing(self._connect()) as db:
            task = db.execute("SELECT tenant_id,owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise KeyError(task_id)
            object_record = self._store_large_payload(str(task[0]), str(task[1]), "artifact",
                content.encode("utf-8"), "application/json; charset=utf-8", {"task_id": task_id, "node_id": node_id})
            stored_content = "" if object_record else content
            # Lineage must resolve to records belonging to this same task.
            for artifact_ref in input_artifact_ids:
                row = db.execute("SELECT 1 FROM artifacts WHERE id=? AND task_id=?", (artifact_ref, task_id)).fetchone()
                if not row:
                    raise ValueError(f"input artifact {artifact_ref!r} is not part of task {task_id}")
            for source_ref in source_refs:
                row = db.execute("SELECT 1 FROM sources WHERE id=? AND task_id=?", (source_ref, task_id)).fetchone()
                if not row:
                    raise ValueError(f"source reference {source_ref!r} is not part of task {task_id}")
            with db:
                version = db.execute("SELECT count(*) FROM artifacts WHERE task_id=? AND node_id=?", (task_id, node_id)).fetchone()[0] + 1
                record = ArtifactRecord(task_id=task_id, tenant_id=task[0], node_id=node_id,
                    capability_id=producer_capability_id, capability_version=producer_capability_version,
                    kind=kind, version=version, sha256=sha, content=content,
                    content_schema_version=content_schema_version, input_artifact_ids=input_artifact_ids,
                    source_refs=source_refs, created_at=now)
                db.execute("INSERT INTO artifacts(task_id,node_id,kind,version,sha256,content,tenant_id,content_schema_version,producer_capability_id,producer_capability_version,input_artifact_ids_json,source_refs_json,storage_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, node_id, kind, version, sha, stored_content, task[0], content_schema_version,
                     producer_capability_id, producer_capability_version,
                     json.dumps(input_artifact_ids, sort_keys=True), json.dumps(source_refs, sort_keys=True),
                     object_record.key if object_record else None))
                artifact_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                if object_record:
                    self._persist_object_record(db, object_record)
                self._consume_usage_db(db, str(task[0]), self._task_owner_db(db, task_id), "storage_bytes", bytes_used=len(content.encode("utf-8")))
                self._append_event_db(db, task_id, "ARTIFACT_CREATED", "SYSTEM", "artifact_store",
                    {"artifact_id": artifact_id, "node_id": node_id, "kind": kind, "version": version,
                     "sha256": sha, "producer_capability_id": producer_capability_id,
                     "producer_capability_version": producer_capability_version,
                     "input_artifact_ids": input_artifact_ids, "source_refs": source_refs,
                     "content_schema_version": content_schema_version})
        return int(artifact_id)

    def artifacts(self, task_id: str, latest_only: bool = True) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id,task_id,tenant_id,node_id,producer_capability_id,producer_capability_version,kind,version,sha256,content,content_schema_version,input_artifact_ids_json,source_refs_json,at,storage_ref FROM artifacts WHERE task_id=? ORDER BY id",
                              (task_id,)).fetchall()
            owner = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        out = []
        for r in rows:
            content = r[9]
            if r[14]:
                content = self._load_object_payload(r[14], str(r[2]), str(owner[0])).decode("utf-8")
            actual = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if actual != r[8]:
                raise ValueError(f"artifact {r[0]} content hash mismatch")
            item = ArtifactRecord(artifact_id=r[0], task_id=r[1], tenant_id=r[2], node_id=r[3],
                capability_id=r[4] or "system", capability_version=r[5] or "1.0", kind=r[6],
                version=r[7], sha256=r[8], content=content, content_schema_version=r[10] or "1.0",
                input_artifact_ids=json.loads(r[11] or "[]"), source_refs=json.loads(r[12] or "[]"),
                created_at=r[13]).model_dump(mode="json", exclude_none=True)
            out.append(item)
        if latest_only:
            latest = {}
            for item in out:
                latest[item["node_id"]] = item
            return list(latest.values())
        return out

    def artifact_records(self, task_id: str, latest_only: bool = True) -> list[ArtifactRecord]:
        return [ArtifactRecord.model_validate(item) for item in self.artifacts(task_id, latest_only=latest_only)]

    def record_node_result(self, task_id: str, result: NodeExecutionResult | dict) -> NodeExecutionResult:
        """Append one validated immutable result per node attempt."""
        record = NodeExecutionResult.model_validate(result)
        with closing(self._connect()) as db:
            artifact = None
            if record.output_artifact_id is not None:
                artifact = db.execute("SELECT sha256,node_id,producer_capability_id,producer_capability_version FROM artifacts WHERE id=? AND task_id=?",
                                      (record.output_artifact_id, task_id)).fetchone()
                if not artifact:
                    raise ValueError("node result output artifact does not belong to the task")
                if str(artifact[1]) != record.node_id:
                    raise ValueError("node result output artifact belongs to a different plan node")
                if artifact[2] != record.capability_id or artifact[3] != record.capability_version:
                    raise ValueError("node result output artifact producer does not match the pinned capability")
                if record.output_sha256 and record.output_sha256 != artifact[0]:
                    raise ValueError("node result output hash does not match its artifact")
            for artifact_id in record.input_artifact_ids:
                if not db.execute("SELECT 1 FROM artifacts WHERE id=? AND task_id=?", (artifact_id, task_id)).fetchone():
                    raise ValueError("node result input artifact does not belong to the task")
            serialized = json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(serialized.encode()).hexdigest()
            with db:
                existing = db.execute("SELECT result_json,result_sha256 FROM node_execution_results WHERE task_id=? AND node_id=? AND attempt_count=?",
                                      (task_id, record.node_id, record.attempt_count)).fetchone()
                if existing:
                    if existing[1] != digest:
                        raise Conflict("node attempt already has a different immutable result")
                    return NodeExecutionResult.model_validate(json.loads(existing[0]))
                db.execute("INSERT INTO node_execution_results(task_id,node_id,attempt_count,result_json,result_sha256,created_at) VALUES(?,?,?,?,?,?)",
                    (task_id, record.node_id, record.attempt_count, serialized, digest,
                     datetime.now(timezone.utc).isoformat()))
                self._append_event_db(db, task_id, "NODE_EXECUTION_RESULT_RECORDED", "SYSTEM", "orchestrator",
                    {"node_id": record.node_id, "attempt_count": record.attempt_count,
                     "status": record.status, "result_sha256": digest})
        return record

    def node_execution_results(self, task_id: str) -> list[NodeExecutionResult]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT result_json,result_sha256 FROM node_execution_results WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        results = []
        for raw, expected in rows:
            if hashlib.sha256(raw.encode()).hexdigest() != expected:
                raise ValueError("node execution result hash mismatch")
            results.append(NodeExecutionResult.model_validate(json.loads(raw)))
        return results

    def add_check_result(self, task_id: str, check: CheckResult | dict) -> CheckResult:
        """Append a check result bound to the exact artifact version/hash it examined."""
        raw = check.model_dump(mode="json") if hasattr(check, "model_dump") else dict(check)
        check_type = raw.get("check_type")
        check_model = {"VERIFIER": VerificationResult,
                       "EVALUATOR": EvaluationResult, "BLIND": EvaluationResult,
                       "ALIGNMENT": EvaluationResult, "AUDITOR": AuditResult}.get(check_type, CheckResult)
        record = check_model.model_validate(raw)
        with closing(self._connect()) as db:
            if record.subject_artifact_id is not None:
                artifact = db.execute("SELECT sha256 FROM artifacts WHERE id=? AND task_id=?",
                                      (record.subject_artifact_id, task_id)).fetchone()
                if not artifact:
                    raise ValueError("check subject artifact does not belong to the task")
                if record.subject_hash and record.subject_hash != artifact[0]:
                    raise ValueError("check subject hash does not match the artifact")
                if not record.subject_hash:
                    record = record.model_copy(update={"subject_hash": artifact[0]})
            serialized = json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(serialized.encode()).hexdigest()
            now = datetime.now(timezone.utc).isoformat()
            with db:
                existing = db.execute("SELECT result_json,result_sha256 FROM check_results WHERE task_id=? AND id=?",
                                      (task_id, record.check_id)).fetchone()
                if existing:
                    if existing[1] != digest:
                        raise Conflict("check id already belongs to a different immutable result")
                    return CheckResult.model_validate(json.loads(existing[0]))
                db.execute("INSERT INTO check_results(id,task_id,subject_artifact_id,subject_hash,result_json,result_sha256,created_at) VALUES(?,?,?,?,?,?,?)",
                    (record.check_id, task_id, record.subject_artifact_id, record.subject_hash,
                     serialized, digest, now))
                self._append_event_db(db, task_id, "ASSURANCE_CHECK_RECORDED", "SYSTEM", "assurance",
                    {"check_id": record.check_id, "check_type": record.check_type,
                     "status": record.status, "subject_artifact_id": record.subject_artifact_id,
                     "subject_hash": record.subject_hash, "result_sha256": digest})
        return record

    def check_results(self, task_id: str) -> list[CheckResult]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT result_json,result_sha256 FROM check_results WHERE task_id=? ORDER BY created_at,id", (task_id,)).fetchall()
        checks = []
        for raw, expected in rows:
            if hashlib.sha256(raw.encode()).hexdigest() != expected:
                raise ValueError("assurance check result hash mismatch")
            payload = json.loads(raw)
            check_model = {"VERIFIER": VerificationResult, "EVALUATOR": EvaluationResult,
                           "BLIND": EvaluationResult, "ALIGNMENT": EvaluationResult,
                           "AUDITOR": AuditResult}.get(payload.get("check_type"), CheckResult)
            checks.append(check_model.model_validate(payload))
        return checks

    def add_clarification(self, clarification: Clarification | dict) -> Clarification:
        """Append a typed user clarification without mutating original intent."""
        record = Clarification.model_validate(clarification)
        task = self.get_task(record.task_id)
        if task.tenant_id != record.tenant_id:
            raise PermissionError("clarification tenant does not own the task")
        self.append_event(record.task_id, "CLARIFICATION_RECORDED", "USER", record.answered_by,
                          {"clarification": record.model_dump(mode="json")})
        return record

    def clarifications(self, task_id: str) -> list[Clarification]:
        return [Clarification.model_validate(event["payload"]["clarification"])
                for event in self.audit_events(task_id)
                if event["event_type"] == "CLARIFICATION_RECORDED" and "clarification" in event["payload"]]

    def record_tool_action(self, action: ToolAction | dict) -> ToolAction:
        """Append one immutable tool-action lifecycle transition."""
        record = ToolAction.model_validate(action)
        self.get_task(record.task_id)
        serialized = json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute("SELECT status,action_json,action_sha256 FROM tool_action_events WHERE task_id=? AND action_id=? ORDER BY id",
                                  (record.task_id, record.action_id)).fetchall()
                prior = [ToolAction.model_validate(json.loads(row[1])) for row in rows]
                allowed = {None: {"STARTED"}, "STARTED": {"SUCCEEDED", "FAILED", "UNKNOWN"}}
                previous = prior[-1].status if prior else None
                if record.status not in allowed.get(previous, set()):
                    existing = next((row for row in rows if row[0] == record.status), None)
                    if existing and existing[2] == digest:
                        db.commit()
                        return record
                    raise Conflict(f"invalid tool action transition {previous!r} -> {record.status}")
                if prior:
                    first = prior[0]
                    identity = (first.task_id, first.tool_id, first.tool_version, first.scope, first.idempotency_key,
                                first.request_sha256, first.authorized_by, first.user_grant_id)
                    current = (record.task_id, record.tool_id, record.tool_version, record.scope, record.idempotency_key,
                               record.request_sha256, record.authorized_by, record.user_grant_id)
                    if identity != current:
                        raise Conflict("tool action identity or request changed during lifecycle")
                db.execute("INSERT INTO tool_action_events(task_id,action_id,status,action_json,action_sha256,created_at) VALUES(?,?,?,?,?,?)",
                           (record.task_id, record.action_id, record.status, serialized, digest, now))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return record

    def reserve_tool_call(self, *, task_id: str, tenant_id: str, tool_id: str,
                          idempotency_key: str, request_sha256: str, max_per_task: int,
                          max_per_tenant: int, window_seconds: int, cost_units: int = 1,
                          max_cost_per_task: int = 100, max_cost_per_tenant: int = 200,
                          retry_failed: bool = True) -> dict:
        """Atomically reserve a tool call, enforce quotas and return cached results."""
        import time
        if not idempotency_key or len(idempotency_key) > 240:
            raise ValueError("tool idempotency key must contain 1-240 characters")
        now_epoch = int(time.time())
        window_start = str(now_epoch - (now_epoch % max(1, int(window_seconds))))
        now = datetime.now(timezone.utc).isoformat()
        action_id = "ta_" + uuid.uuid4().hex[:24]
        with self.transaction() as db:
            task = db.execute("SELECT owner_id,tenant_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                raise KeyError(task_id)
            actual_tenant = task[1] or f"tenant:{task[0]}"
            if actual_tenant != tenant_id:
                raise PermissionError("tool call tenant does not own the task")
            row = db.execute("SELECT request_sha256,status,response_json,response_sha256,action_id,attempt_count "
                             "FROM tool_call_idempotency WHERE tenant_id=? AND task_id=? AND tool_id=? AND idempotency_key=?",
                             (tenant_id, task_id, tool_id, idempotency_key)).fetchone()
            if row:
                if row[0] != request_sha256:
                    raise Conflict("idempotency key was reused with a different request")
                if row[1] == "SUCCEEDED":
                    return {"cached": True, "response_json": row[2], "response_sha256": row[3],
                            "action_id": row[4], "attempt_count": row[5]}
                if row[1] in {"STARTED", "UNKNOWN"}:
                    raise Conflict("an identical tool operation is already in progress or has an unknown outcome; reconcile before retrying")
                if row[1] == "FAILED" and not retry_failed:
                    raise Conflict("the previous operation failed but its non-idempotent result requires reconciliation before retry")
                attempts = int(row[5]) + 1
                db.execute("UPDATE tool_call_idempotency SET status='STARTED',action_id=?,attempt_count=?,response_json=NULL,response_sha256=NULL,started_at=?,updated_at=? "
                           "WHERE tenant_id=? AND task_id=? AND tool_id=? AND idempotency_key=?",
                           (action_id, attempts, now, now, tenant_id, task_id, tool_id, idempotency_key))
            else:
                attempts = 1
                db.execute("INSERT INTO tool_call_idempotency(tenant_id,task_id,tool_id,idempotency_key,request_sha256,status,action_id,attempt_count,started_at,updated_at) "
                           "VALUES(?,?,?,?,?,'STARTED',?,1,?,?)",
                           (tenant_id, task_id, tool_id, idempotency_key, request_sha256, action_id, now, now))
            # Lifetime task budget counts actual attempts, including failed attempts.
            db.execute("INSERT INTO tool_rate_windows(tenant_id,task_id,tool_id,window_start,call_count,cost_units,updated_at) VALUES(?,?,?,?,1,?,?) "
                       "ON CONFLICT(tenant_id,task_id,tool_id,window_start) DO UPDATE SET call_count=tool_rate_windows.call_count+1,cost_units=tool_rate_windows.cost_units+excluded.cost_units,updated_at=excluded.updated_at",
                       (tenant_id, task_id, tool_id, "ALL", int(cost_units), now))
            task_bucket = db.execute("SELECT call_count,cost_units FROM tool_rate_windows WHERE tenant_id=? AND task_id=? AND tool_id=? AND window_start='ALL'",
                                     (tenant_id, task_id, tool_id)).fetchone()
            task_count, task_cost = task_bucket
            if task_count > int(max_per_task) or task_cost > int(max_cost_per_task):
                db.execute("UPDATE tool_call_idempotency SET status='FAILED',updated_at=? WHERE tenant_id=? AND task_id=? AND tool_id=? AND idempotency_key=?",
                           (now, tenant_id, task_id, tool_id, idempotency_key))
                raise Conflict("task tool-call budget exhausted")
            for bucket_task, label in (("*", "tenant"), (task_id, "task")):
                db.execute("INSERT INTO tool_rate_windows(tenant_id,task_id,tool_id,window_start,call_count,cost_units,updated_at) VALUES(?,?,?,?,1,?,?) "
                           "ON CONFLICT(tenant_id,task_id,tool_id,window_start) DO UPDATE SET call_count=tool_rate_windows.call_count+1,cost_units=tool_rate_windows.cost_units+excluded.cost_units,updated_at=excluded.updated_at",
                           (tenant_id, bucket_task, tool_id, window_start, int(cost_units), now))
                bucket = db.execute("SELECT call_count,cost_units FROM tool_rate_windows WHERE tenant_id=? AND task_id=? AND tool_id=? AND window_start=?",
                                    (tenant_id, bucket_task, tool_id, window_start)).fetchone()
                count, spent = bucket
                limit = int(max_per_tenant if label == "tenant" else max_per_task)
                cost_limit = int(max_cost_per_tenant if label == "tenant" else max_cost_per_task)
                if count > limit or spent > cost_limit:
                    raise Conflict(f"{label} tool rate or cost limit exceeded")
        return {"cached": False, "action_id": action_id, "attempt_count": attempts}

    def complete_tool_call(self, *, tenant_id: str, task_id: str, tool_id: str,
                           idempotency_key: str, action_id: str, status: str,
                           response_json: str | None = None, response_sha256: str | None = None) -> None:
        if status not in {"SUCCEEDED", "FAILED", "UNKNOWN"}:
            raise ValueError("invalid tool operation terminal status")
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as db:
            row = db.execute("SELECT status,action_id FROM tool_call_idempotency WHERE tenant_id=? AND task_id=? AND tool_id=? AND idempotency_key=?",
                             (tenant_id, task_id, tool_id, idempotency_key)).fetchone()
            if not row or row[0] != "STARTED" or row[1] != action_id:
                raise Conflict("tool operation reservation is stale or already finalized")
            db.execute("UPDATE tool_call_idempotency SET status=?,response_json=?,response_sha256=?,updated_at=? "
                       "WHERE tenant_id=? AND task_id=? AND tool_id=? AND idempotency_key=?",
                       (status, response_json, response_sha256, now, tenant_id, task_id, tool_id, idempotency_key))

    def add_tool_grant(self, grant: ToolGrant | dict) -> ToolGrant:
        """Append a user-authorized tool grant after checking task ownership."""
        record = ToolGrant.model_validate(grant)
        now = datetime.now(timezone.utc).isoformat()
        serialized = json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        with self.transaction() as db:
            row = db.execute("SELECT owner_id,tenant_id FROM tasks WHERE id=?", (record.task_id,)).fetchone()
            if not row:
                raise KeyError(record.task_id)
            actual_tenant = row[1] or f"tenant:{row[0]}"
            if row[0] != record.owner_id or row[0] != record.granted_by or actual_tenant != record.tenant_id:
                raise PermissionError("tool grant must be created by the task owner in its tenant")
            db.execute("INSERT INTO tool_grant_events(grant_id,task_id,event_type,grant_json,grant_sha256,created_at) VALUES(?,?,?,?,?,?)",
                       (record.grant_id, record.task_id, "GRANTED", serialized, digest, now))
            self._append_event_db(db, record.task_id, "TOOL_GRANT_CREATED", "USER", record.granted_by,
                                  {"grant_id": record.grant_id, "tool_id": record.tool_id,
                                   "tool_version": record.tool_version, "scopes": record.scopes,
                                   "expires_at": record.expires_at})
        return record

    def revoke_tool_grant(self, grant_id: str, task_id: str, owner_id: str, reason: str = "") -> ToolGrant:
        """Append a revocation event; the original grant remains immutable."""
        now = datetime.now(timezone.utc).isoformat()
        with self.transaction() as db:
            owner = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not owner or owner[0] != owner_id:
                raise KeyError(task_id)
            rows = db.execute("SELECT event_type,grant_json,grant_sha256 FROM tool_grant_events WHERE task_id=? AND grant_id=? ORDER BY id",
                              (task_id, grant_id)).fetchall()
            if not rows:
                raise KeyError(grant_id)
            for _event_type, raw, expected in rows:
                if hashlib.sha256(raw.encode()).hexdigest() != expected:
                    raise ValueError("tool grant event hash mismatch")
            current = ToolGrant.model_validate(json.loads(rows[-1][1]))
            if current.status == "REVOKED":
                return current
            revoked = current.model_copy(update={"status": "REVOKED", "revoked_at": now,
                                                  "reason": reason[:1000]})
            serialized = json.dumps(revoked.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(serialized.encode()).hexdigest()
            db.execute("INSERT INTO tool_grant_events(grant_id,task_id,event_type,grant_json,grant_sha256,created_at) VALUES(?,?,?,?,?,?)",
                       (grant_id, task_id, "REVOKED", serialized, digest, now))
            self._append_event_db(db, task_id, "TOOL_GRANT_REVOKED", "USER", owner_id,
                                  {"grant_id": grant_id, "tool_id": current.tool_id, "reason": reason[:1000]})
        return revoked

    def tool_grants(self, task_id: str, owner_id: str, *, include_revoked: bool = False) -> list[ToolGrant]:
        with closing(self._connect()) as db:
            owner = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not owner or owner[0] != owner_id:
                raise KeyError(task_id)
            rows = db.execute("SELECT grant_id,event_type,grant_json,grant_sha256 FROM tool_grant_events WHERE task_id=? ORDER BY id",
                              (task_id,)).fetchall()
        latest: dict[str, ToolGrant] = {}
        for grant_id, _event_type, raw, expected in rows:
            if hashlib.sha256(raw.encode()).hexdigest() != expected:
                raise ValueError("tool grant event hash mismatch")
            item = ToolGrant.model_validate(json.loads(raw))
            latest[grant_id] = item
        items = [item for item in latest.values() if include_revoked or item.status == "GRANTED"]
        return sorted(items, key=lambda x: (x.created_at, x.grant_id))

    def tool_grant_history(self, task_id: str, owner_id: str) -> list[ToolGrant]:
        """Return all immutable grant lifecycle events after verifying hashes."""
        with closing(self._connect()) as db:
            owner = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not owner or owner[0] != owner_id:
                raise KeyError(task_id)
            rows = db.execute("SELECT grant_json,grant_sha256 FROM tool_grant_events WHERE task_id=? ORDER BY id",
                              (task_id,)).fetchall()
        events = []
        for raw, expected in rows:
            if hashlib.sha256(raw.encode()).hexdigest() != expected:
                raise ValueError("tool grant event hash mismatch")
            events.append(ToolGrant.model_validate(json.loads(raw)))
        return events

    def authorized_tool_grant(self, task_id: str, owner_id: str, tenant_id: str,
                              tool_id: str, tool_version: str, required_scopes: list[str]) -> ToolGrant | None:
        now = datetime.now(timezone.utc)
        for grant in reversed(self.tool_grants(task_id, owner_id)):
            if grant.status != "GRANTED" or grant.tenant_id != tenant_id:
                continue
            if grant.tool_id != tool_id or grant.tool_version != tool_version:
                continue
            if not set(required_scopes).issubset(set(grant.scopes)):
                continue
            if grant.expires_at:
                try:
                    expiry = datetime.fromisoformat(grant.expires_at.replace("Z", "+00:00"))
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    if expiry <= now:
                        continue
                except ValueError:
                    continue
            return grant
        return None

    def tool_actions(self, task_id: str) -> list[ToolAction]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT action_json,action_sha256 FROM tool_action_events WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        records = []
        for raw, expected in rows:
            if hashlib.sha256(raw.encode()).hexdigest() != expected:
                raise ValueError("tool action event hash mismatch")
            records.append(ToolAction.model_validate(json.loads(raw)))
        return records

    def add_skill(self, skill_id: str, task_id: str, name: str, manifest: dict) -> None:
        manifest = SkillManifest.model_validate(manifest).model_dump(mode="json")
        if manifest["skill_id"] != skill_id:
            raise ValueError("skill manifest ID does not match persistence key")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO skills(id,task_id,name,status,manifest) VALUES(?,?,?,?,?)",
                           (skill_id, task_id, name, "DRAFT", json.dumps(manifest)))
                db.execute("INSERT INTO skill_versions(skill_id,version,manifest,status,created_at) VALUES(?,?,?,?,?)",
                           (skill_id, int(manifest.get("version", 1)), json.dumps(manifest), "DRAFT", now))
                self._append_event_db(db, task_id, "SKILL_DRAFT_CREATED", "SYSTEM", "skill_compiler", {"skill_id": skill_id, "version": manifest.get("version", 1)})
                db.commit()
            except Exception:
                db.rollback()
                raise

    def get_skill(self, skill_id: str, owner_id: str | None = None) -> dict:
        with closing(self._connect()) as db:
            if owner_id is None:
                row = db.execute("SELECT id,task_id,name,status,manifest FROM skills WHERE id=?", (skill_id,)).fetchone()
            else:
                row = db.execute("SELECT s.id,s.task_id,s.name,s.status,s.manifest FROM skills s JOIN tasks t ON t.id=s.task_id WHERE s.id=? AND t.owner_id=?", (skill_id, owner_id)).fetchone()
        if not row:
            raise KeyError(skill_id)
        manifest = SkillManifest.model_validate(json.loads(row[4]))
        return {"id": row[0], "task_id": row[1], "name": row[2], "status": row[3], "manifest": manifest.model_dump(mode="json")}

    def get_skill_manifest(self, skill_id: str, owner_id: str | None = None) -> SkillManifest:
        record = self.get_skill(skill_id, owner_id)
        return SkillManifest.model_validate(record["manifest"])

    def get_skill_version(self, skill_id: str, version: int, owner_id: str | None = None) -> dict:
        with closing(self._connect()) as db:
            if owner_id is None:
                row = db.execute("SELECT manifest,status FROM skill_versions WHERE skill_id=? AND version=?",
                                 (skill_id, version)).fetchone()
            else:
                row = db.execute("SELECT sv.manifest,sv.status FROM skill_versions sv JOIN skills s ON s.id=sv.skill_id JOIN tasks t ON t.id=s.task_id WHERE sv.skill_id=? AND sv.version=? AND t.owner_id=?",
                                 (skill_id, version, owner_id)).fetchone()
        if row:
            return {"manifest": json.loads(row[0]), "status": row[1]}
        # v0.7 compatibility: skills created before the version table existed.
        current = self.get_skill(skill_id, owner_id)
        if int(current["manifest"].get("version", 1)) == version:
            return {"manifest": current["manifest"], "status": current["status"]}
        raise KeyError(f"skill version {skill_id}@{version}")

    def save_skill(self, skill_id: str, status: str, manifest: dict) -> None:
        """Persist a skill transition without losing concurrent additive negatives.

        Skill test completion can race with a user adding a negative trigger example.
        Serialize the read/merge/write under the database transaction and preserve
        every already-persisted negative example. Approved versions remain immutable.
        """
        from copy import deepcopy

        incoming = SkillManifest.model_validate(manifest).model_dump(mode="json")
        if incoming["skill_id"] != skill_id:
            raise ValueError("skill manifest ID does not match persistence key")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT task_id,status,manifest FROM skills WHERE id=?", (skill_id,)).fetchone()
                if not row:
                    raise NotFound(f"skill not found: {skill_id}")
                task_id, current_status, current_raw = row[0], row[1], row[2]
                current_manifest = json.loads(current_raw)
                if current_status == "APPROVED" and status != "APPROVED":
                    raise Conflict("approved skill versions are immutable; create a new version")
                if current_status == "APPROVED" and incoming != current_manifest:
                    raise Conflict("approved skill versions are immutable; create a new version")

                # Negative trigger examples are append-only while a test run is
                # finishing. Preserve additions committed after the worker read its
                # snapshot instead of allowing the final status write to erase them.
                incoming = deepcopy(incoming)
                trigger = incoming.setdefault("trigger_definition", {})
                current_trigger = current_manifest.get("trigger_definition") or {}
                incoming_negatives = list(trigger.get("negative_examples") or [])
                merged_negatives = list(current_trigger.get("negative_examples") or [])
                for example in incoming_negatives:
                    if example not in merged_negatives:
                        merged_negatives.append(example)
                trigger["negative_examples"] = merged_negatives
                incoming = SkillManifest.model_validate(incoming).model_dump(mode="json")

                db.execute("UPDATE skills SET status=?,manifest=? WHERE id=?",
                           (status, json.dumps(incoming), skill_id))
                # Version rows are append-only. A status transition may update the current
                # draft version, but must never rewrite a previously approved snapshot.
                existing = db.execute("SELECT status FROM skill_versions WHERE skill_id=? AND version=?",
                                      (skill_id, int(incoming.get("version", 1)))).fetchone()
                if existing and existing[0] == "APPROVED":
                    if status != "APPROVED" or json.loads(current_raw) != incoming:
                        raise Conflict("approved skill versions are immutable; create a new version")
                elif existing:
                    db.execute("UPDATE skill_versions SET manifest=?,status=? WHERE skill_id=? AND version=?",
                               (json.dumps(incoming), status, skill_id, int(incoming.get("version", 1))))
                else:
                    db.execute("INSERT INTO skill_versions(skill_id,version,manifest,status,created_at) VALUES(?,?,?,?,?)",
                               (skill_id, int(incoming.get("version", 1)), json.dumps(incoming), status, now))
                self._append_event_db(db, task_id, "SKILL_STATUS_CHANGED", "SYSTEM", "skill_registry",
                                      {"skill_id": skill_id, "status": status, "version": incoming.get("version", 1)})
                db.commit()
            except Exception:
                db.rollback()
                raise

    def skill_versions(self, skill_id: str, owner_id: str | None = None) -> list[dict]:
        # Ownership is checked before exposing version metadata.
        current = self.get_skill(skill_id, owner_id)
        with closing(self._connect()) as db:
            rows = db.execute("SELECT version,status,created_at,manifest FROM skill_versions WHERE skill_id=? ORDER BY version DESC", (skill_id,)).fetchall()
        return [{"version": int(v), "status": status, "created_at": created,
                 "manifest_sha256": hashlib.sha256(raw.encode()).hexdigest()}
                for v, status, created, raw in rows]

    def create_skill_version(self, skill_id: str, owner_id: str) -> dict:
        current = self.get_skill(skill_id, owner_id)
        if current["status"] not in ("APPROVED", "DEPRECATED"):
            raise Conflict("a new version can only be created from an approved workflow")
        from copy import deepcopy
        manifest = deepcopy(current["manifest"])
        manifest["version"] = int(manifest.get("version", 1)) + 1
        manifest["approval_status"] = "DRAFT"
        manifest["test_results"] = {"producer": None, "evaluator": None, "results": []}
        manifest["trigger_definition"]["negative_examples"] = list(manifest["trigger_definition"].get("negative_examples") or [])
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO skill_versions(skill_id,version,manifest,status,created_at) VALUES(?,?,?,?,?)",
                           (skill_id, manifest["version"], json.dumps(manifest), "DRAFT", now))
                db.execute("UPDATE skills SET status='DRAFT',manifest=? WHERE id=?", (json.dumps(manifest), skill_id))
                self._append_event_db(db, current["task_id"], "SKILL_VERSION_DRAFT_CREATED", "USER", owner_id,
                                      {"skill_id": skill_id, "version": manifest["version"]})
                db.commit()
            except Exception:
                db.rollback(); raise
        return self.get_skill(skill_id, owner_id)

    def transition_skill_lifecycle(self, skill_id: str, owner_id: str, status: str) -> dict:
        if status not in ("DEPRECATED", "REVOKED"):
            raise ValueError("unsupported lifecycle status")
        current = self.get_skill(skill_id, owner_id)
        if current["status"] not in ("APPROVED", "DEPRECATED"):
            raise Conflict("only an approved workflow can be deprecated or revoked")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE skills SET status=? WHERE id=?", (status, skill_id))
                self._append_event_db(db, current["task_id"], "SKILL_" + status, "USER", owner_id,
                                      {"skill_id": skill_id, "version": current["manifest"].get("version")})
                db.commit()
            except Exception:
                db.rollback(); raise
        return self.get_skill(skill_id, owner_id)

    def skills(self, task_id: str | None = None) -> list[dict]:
        q, args = ("SELECT id FROM skills WHERE task_id=? ORDER BY at", (task_id,)) if task_id else ("SELECT id FROM skills ORDER BY at", ())
        with closing(self._connect()) as db:
            ids = [r[0] for r in db.execute(q, args)]
        return [self.get_skill(i) for i in ids]

    def skills_for_owner(self, owner_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            ids = [r[0] for r in db.execute("SELECT s.id FROM skills s JOIN tasks t ON t.id=s.task_id WHERE t.owner_id=? ORDER BY s.at DESC", (owner_id,))]
        return [self.get_skill(i, owner_id) for i in ids]

    def create_user(self, user_id: str, email: str, salt: str, password_hash: str) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO users(id,email,salt,password_hash,created_at,status) VALUES(?,?,?,?,?,'ACTIVE')",
                           (user_id, email.lower().strip(), salt, password_hash, now))
                self._ensure_tenant(db, user_id)
                db.commit()
            except Exception:
                db.rollback()
                raise
        record = UserRecord(user_id=user_id, email=email.lower().strip(), created_at=now,
                            status="ACTIVE").model_dump(mode="json")
        # Legacy API clients use ``id``; keep it as a projection alias while
        # canonical persistence and new contracts use ``user_id``.
        return {**record, "id": user_id}

    def user_by_email(self, email: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,email,salt,password_hash,created_at,status FROM users WHERE email=?",
                             (email.lower().strip(),)).fetchone()
        if not row:
            return None
        return {"id": row[0], "email": row[1], "salt": row[2], "password_hash": row[3], "created_at": row[4], "status": row[5]}

    def user_by_id(self, user_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,email,created_at,status FROM users WHERE id=?", (user_id,)).fetchone()
        return ({"id": row[0], "email": row[1], "created_at": row[2], "status": row[3]} if row else None)

    def grant_project_membership(self, project_owner_id: str, actor_id: str, project_ref: str,
                                 member_email: str, role: str = "VIEWER") -> dict:
        role = role.upper()
        if role not in {"EDITOR", "VIEWER"}:
            raise ValueError("project role must be EDITOR or VIEWER")
        if actor_id != project_owner_id:
            raise PermissionError("only the project owner can manage project access")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref or ""):
            raise ValueError("invalid project reference")
        email = member_email.strip().casefold()
        now = datetime.now(timezone.utc).isoformat()
        tenant_id = f"tenant:{project_owner_id}"
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                target = db.execute("SELECT id,status FROM users WHERE email=?", (email,)).fetchone()
                member = db.execute("SELECT status FROM tenant_memberships WHERE tenant_id=? AND user_id=?", (tenant_id, target[0] if target else "")).fetchone()
                if not target or target[1] != "ACTIVE" or not member or member[0] != "ACTIVE":
                    raise ValueError("project collaborators must be active members of the project owner's workspace")
                db.execute("INSERT INTO project_memberships(tenant_id,project_owner_id,project_ref,user_id,role,status,granted_by,created_at) VALUES(?,?,?,?,?,'ACTIVE',?,?) ON CONFLICT(tenant_id,project_owner_id,project_ref,user_id) DO UPDATE SET role=excluded.role,status='ACTIVE',granted_by=excluded.granted_by,created_at=excluded.created_at",
                           (tenant_id, project_owner_id, project_ref, target[0], role, actor_id, now))
                self._record_security_event_db(db, tenant_id, actor_id, "PROJECT_ACCESS_GRANTED", "project", project_ref,
                                               {"member_id_sha256": hashlib.sha256(target[0].encode()).hexdigest(), "role": role})
                db.commit()
            except Exception:
                db.rollback(); raise
        return {"project_ref": project_ref, "user_id": target[0], "email": email, "role": role, "status": "ACTIVE"}

    def project_memberships(self, project_owner_id: str, actor_id: str, project_ref: str) -> list[dict]:
        if project_owner_id != actor_id:
            raise PermissionError("only the project owner can list project access")
        with closing(self._connect()) as db:
            rows = db.execute("SELECT pm.user_id,u.email,pm.role,pm.status,pm.created_at FROM project_memberships pm JOIN users u ON u.id=pm.user_id WHERE pm.tenant_id=? AND pm.project_owner_id=? AND pm.project_ref=? ORDER BY pm.created_at,pm.user_id",
                              (f"tenant:{project_owner_id}", project_owner_id, project_ref)).fetchall()
        return [{"user_id": r[0], "email": r[1], "role": r[2], "status": r[3], "created_at": r[4]} for r in rows]

    def revoke_project_membership(self, project_owner_id: str, actor_id: str, project_ref: str, member_id: str) -> bool:
        if project_owner_id != actor_id:
            raise PermissionError("only the project owner can revoke project access")
        tenant_id = f"tenant:{project_owner_id}"
        with closing(self._connect()) as db:
            changed = db.execute("UPDATE project_memberships SET status='REVOKED' WHERE tenant_id=? AND project_owner_id=? AND project_ref=? AND user_id=? AND status='ACTIVE'",
                                 (tenant_id, project_owner_id, project_ref, member_id)).rowcount
            if changed:
                self._record_security_event_db(db, tenant_id, actor_id, "PROJECT_ACCESS_REVOKED", "project", project_ref,
                                               {"member_id_sha256": hashlib.sha256(member_id.encode()).hexdigest()})
                db.commit()
        return bool(changed)

    def user_by_email_by_id_for_auth(self, user_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,email,salt,password_hash,created_at,status FROM users WHERE id=?", (user_id,)).fetchone()
        return ({"id": row[0], "email": row[1], "salt": row[2], "password_hash": row[3], "created_at": row[4], "status": row[5]} if row else None)

    def user_record(self, user_id: str) -> UserRecord | None:
        row = self.user_by_id(user_id)
        return UserRecord(user_id=row["id"], email=row["email"], created_at=row["created_at"],
                          status=row["status"]) if row else None

    def tenant_record(self, owner_id: str) -> TenantRecord:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,display_name,status,created_at FROM tenants WHERE id=?",
                             (f"tenant:{owner_id}",)).fetchone()
        if not row:
            raise KeyError(f"tenant:{owner_id}")
        return TenantRecord(tenant_id=row[0], display_name=row[1], status=row[2], created_at=row[3])

    @staticmethod
    def _record_security_event_db(db, tenant_id: str | None, actor_id: str | None, event_type: str,
                                  target_type: str | None = None, target_id: str | None = None,
                                  details: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        safe_details = redact_mapping(details or {})
        body = json.dumps(safe_details, sort_keys=True, separators=(",", ":"))
        db.execute("INSERT INTO security_events(tenant_id,actor_id,event_type,target_type,target_id_hash,detail_json,detail_sha256,created_at) VALUES(?,?,?,?,?,?,?,?)",
                   (tenant_id, actor_id, event_type, target_type,
                    hashlib.sha256(target_id.encode()).hexdigest() if target_id else None,
                    body, hashlib.sha256(body.encode()).hexdigest(), now))

    @staticmethod
    def _append_membership_event_db(db, tenant_id: str, user_id: str, actor_id: str,
                                    event_type: str, role: str, payload: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        body = json.dumps(redact_mapping(payload or {}), sort_keys=True, separators=(",", ":"))
        db.execute("INSERT INTO tenant_membership_events(tenant_id,user_id,actor_id,event_type,role,payload_json,payload_sha256,created_at) VALUES(?,?,?,?,?,?,?,?)",
                   (tenant_id, user_id, actor_id, event_type, role, body, hashlib.sha256(body.encode()).hexdigest(), now))

    def tenant_memberships_for_user(self, user_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT t.id,t.display_name,t.status,m.role,m.status,m.created_at FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id WHERE m.user_id=? AND m.status='ACTIVE' AND t.status='ACTIVE' ORDER BY t.created_at,t.id", (user_id,)).fetchall()
        return [{"tenant_id": r[0], "display_name": r[1], "tenant_status": r[2], "role": r[3], "membership_status": r[4], "joined_at": r[5]} for r in rows]

    def tenant_members(self, tenant_id: str, actor_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            actor = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
            if not actor or self.ROLE_RANK.get(str(actor[0]), 0) < self.ROLE_RANK["ADMIN"]:
                raise PermissionError("workspace admin permission required")
            rows = db.execute("SELECT m.user_id,u.email,m.role,m.status,m.created_at FROM tenant_memberships m JOIN users u ON u.id=m.user_id WHERE m.tenant_id=? ORDER BY m.created_at,m.user_id", (tenant_id,)).fetchall()
        return [{"user_id": r[0], "email": r[1], "role": r[2], "status": r[3], "joined_at": r[4]} for r in rows]

    def tenant_membership_events(self, tenant_id: str, actor_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            actor = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
            if not actor or self.ROLE_RANK.get(str(actor[0]), 0) < self.ROLE_RANK["ADMIN"]:
                raise PermissionError("workspace admin permission required")
            rows = db.execute("SELECT id,user_id,actor_id,event_type,role,payload_json,payload_sha256,created_at FROM tenant_membership_events WHERE tenant_id=? ORDER BY id", (tenant_id,)).fetchall()
        output = []
        for row in rows:
            payload = row[5] or "{}"
            if hashlib.sha256(payload.encode()).hexdigest() != row[6]:
                raise ValueError("tenant membership event payload hash mismatch")
            output.append({"sequence": row[0], "user_id": row[1], "actor_id": row[2],
                           "event_type": row[3], "role": row[4], "payload": json.loads(payload),
                           "created_at": row[7]})
        return output

    def add_tenant_member(self, tenant_id: str, actor_id: str, email: str, role: str) -> dict:
        role = role.upper()
        if role not in {"ADMIN", "MEMBER", "VIEWER"}:
            raise ValueError("new members may be assigned ADMIN, MEMBER or VIEWER")
        email = email.strip().casefold()
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                actor = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
                if not actor or self.ROLE_RANK.get(str(actor[0]), 0) < self.ROLE_RANK["ADMIN"]:
                    raise PermissionError("workspace admin permission required")
                if actor[0] == "ADMIN" and role == "ADMIN":
                    raise PermissionError("only workspace owners may appoint another admin")
                user = db.execute("SELECT id,email,status FROM users WHERE email=?", (email,)).fetchone()
                if not user or user[2] != "ACTIVE":
                    raise ValueError("the invited account must already exist and be active")
                tenant = db.execute("SELECT status FROM tenants WHERE id=?", (tenant_id,)).fetchone()
                if not tenant or tenant[0] != "ACTIVE":
                    raise KeyError(tenant_id)
                db.execute("INSERT INTO tenant_memberships(tenant_id,user_id,role,status,created_at) VALUES(?,?,?,'ACTIVE',?) ON CONFLICT(tenant_id,user_id) DO UPDATE SET role=excluded.role,status='ACTIVE',created_at=excluded.created_at", (tenant_id, user[0], role, now))
                self._append_membership_event_db(db, tenant_id, str(user[0]), actor_id, "MEMBER_ADDED", role, {"role": role})
                self._record_security_event_db(db, tenant_id, actor_id, "TENANT_MEMBER_ADDED", "user", str(user[0]), {"role": role})
                db.commit()
            except Exception:
                db.rollback(); raise
        return {"tenant_id": tenant_id, "user_id": user[0], "email": user[1], "role": role, "status": "ACTIVE"}

    def update_tenant_member_role(self, tenant_id: str, actor_id: str, member_id: str, role: str) -> dict:
        role = role.upper()
        if role not in {"ADMIN", "MEMBER", "VIEWER"}:
            raise ValueError("role must be ADMIN, MEMBER or VIEWER")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                actor = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
                target = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, member_id)).fetchone()
                if not actor or not target:
                    raise KeyError(member_id)
                if target[0] == "OWNER" or (actor[0] != "OWNER" and
                        (actor[0] != "ADMIN" or target[0] == "ADMIN" or role == "ADMIN")):
                    raise PermissionError("role change requires workspace owner permission")
                db.execute("UPDATE tenant_memberships SET role=? WHERE tenant_id=? AND user_id=?", (role, tenant_id, member_id))
                self._append_membership_event_db(db, tenant_id, member_id, actor_id, "ROLE_CHANGED", role)
                self._record_security_event_db(db, tenant_id, actor_id, "TENANT_MEMBER_ROLE_CHANGED", "user", member_id, {"role": role})
                db.commit()
            except Exception:
                db.rollback(); raise
        return {"tenant_id": tenant_id, "user_id": member_id, "role": role, "updated_at": now}

    def remove_tenant_member(self, tenant_id: str, actor_id: str, member_id: str) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                actor = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
                target = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, member_id)).fetchone()
                if not actor or not target:
                    raise KeyError(member_id)
                if target[0] == "OWNER" or (actor[0] != "OWNER" and (actor[0] != "ADMIN" or target[0] == "ADMIN")):
                    raise PermissionError("cannot remove this workspace member")
                db.execute("UPDATE tenant_memberships SET status='REVOKED' WHERE tenant_id=? AND user_id=?", (tenant_id, member_id))
                db.execute("UPDATE project_memberships SET status='REVOKED' WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, member_id))
                self._append_membership_event_db(db, tenant_id, member_id, actor_id, "MEMBER_REMOVED", str(target[0]))
                self._record_security_event_db(db, tenant_id, actor_id, "TENANT_MEMBER_REMOVED", "user", member_id, {})
                db.commit()
            except Exception:
                db.rollback(); raise
        return True

    def reserve_auth_attempt(self, dimension: str, key_hash: str, maximum: int, since: str) -> bool:
        """Atomically reserve one rate-limit slot across threads and API replicas.

        The append-only ATTEMPT row is inserted in the same write transaction as
        the count. A read-then-write check in the API process is not sufficient:
        concurrent replicas could otherwise all pass the same threshold.
        """
        if dimension not in {"ip", "email", "recovery"} or not key_hash or maximum < 1:
            raise ValueError("invalid auth attempt reservation")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            if self.backend == "postgresql":
                db.execute("BEGIN")
                # Transaction-scoped advisory lock serializes attempts for this
                # exact rate-limit key across API replicas. SQLite uses its
                # BEGIN IMMEDIATE database write lock below.
                db.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (f"probatum-auth:{dimension}:{key_hash}",))
            else:
                db.execute("BEGIN IMMEDIATE")
            try:
                count = int(db.execute(
                    "SELECT COUNT(*) FROM auth_attempt_events WHERE dimension=? AND key_hash=? AND result='ATTEMPT' AND created_at>=?",
                    (dimension, key_hash, since)).fetchone()[0])
                if count >= maximum:
                    db.rollback()
                    return False
                db.execute("INSERT INTO auth_attempt_events(dimension,key_hash,result,created_at) VALUES(?,?, 'ATTEMPT',?)",
                           (dimension, key_hash, now))
                db.commit()
                return True
            except Exception:
                db.rollback()
                raise

    def record_auth_attempt(self, dimension: str, key_hash: str, result: str) -> None:
        if dimension not in {"ip", "email", "recovery"} or result not in {"SUCCESS", "FAILURE", "REGISTER"}:
            raise ValueError("invalid auth attempt record")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO auth_attempt_events(dimension,key_hash,result,created_at) VALUES(?,?,?,?)", (dimension, key_hash, result, now))

    def auth_attempt_count(self, dimension: str, key_hash: str, since: str, result_filter: str = "FAILURE") -> int:
        if result_filter == "ANY":
            predicate, args = "", (dimension, key_hash, since)
        else:
            predicate, args = " AND result=?", (dimension, key_hash, since, result_filter)
        with closing(self._connect()) as db:
            return int(db.execute("SELECT COUNT(*) FROM auth_attempt_events WHERE dimension=? AND key_hash=? AND created_at>=?" + predicate, args).fetchone()[0])

    def record_security_event(self, tenant_id: str | None, actor_id: str | None, event_type: str,
                              target_type: str | None = None, target_id: str | None = None,
                              details: dict | None = None) -> None:
        with closing(self._connect()) as db, db:
            self._record_security_event_db(db, tenant_id, actor_id, event_type, target_type, target_id, details)

    def security_events(self, tenant_id: str, actor_id: str) -> list[dict]:
        # Only tenant owners/admins can inspect security metadata; payloads never include credentials.
        with closing(self._connect()) as db:
            membership = db.execute("SELECT role FROM tenant_memberships WHERE tenant_id=? AND user_id=? AND status='ACTIVE'", (tenant_id, actor_id)).fetchone()
            if not membership or self.ROLE_RANK.get(str(membership[0]), 0) < self.ROLE_RANK["ADMIN"]:
                raise PermissionError("workspace admin permission required")
            rows = db.execute("SELECT id,actor_id,event_type,target_type,target_id_hash,detail_json,detail_sha256,created_at FROM security_events WHERE tenant_id=? ORDER BY id DESC LIMIT 500", (tenant_id,)).fetchall()
        output = []
        for r in rows:
            if hashlib.sha256((r[5] or "{}").encode()).hexdigest() != r[6]:
                raise ValueError("security event detail hash mismatch")
            output.append({"sequence": r[0], "actor_id": r[1], "event_type": r[2], "target_type": r[3],
                           "target_id_sha256": r[4], "details": json.loads(r[5] or "{}"), "created_at": r[7]})
        return output

    def store_recovery_code_hashes(self, user_id: str, hashes: list[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("DELETE FROM password_recovery_codes WHERE user_id=?", (user_id,))
                for code_hash in hashes:
                    db.execute("INSERT INTO password_recovery_codes(code_id,user_id,code_hash,created_at,used_at) VALUES(?,?,?,?,NULL)", ("rc_" + uuid.uuid4().hex, user_id, code_hash, now))
                db.commit()
            except Exception:
                db.rollback(); raise

    def reset_password_with_recovery_code(self, email: str, code_hash: str, salt: str, password_hash: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                user = db.execute("SELECT id FROM users WHERE email=? AND status='ACTIVE'", (email.strip().casefold(),)).fetchone()
                if not user:
                    db.rollback(); return False
                code = db.execute("SELECT code_id FROM password_recovery_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL", (user[0], code_hash)).fetchone()
                if not code or not db.execute("UPDATE password_recovery_codes SET used_at=? WHERE code_id=? AND used_at IS NULL", (now, code[0])).rowcount:
                    db.rollback(); return False
                db.execute("UPDATE users SET salt=?,password_hash=?,password_changed_at=? WHERE id=?", (salt, password_hash, now, user[0]))
                db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now, user[0]))
                self._record_security_event_db(db, f"tenant:{user[0]}", user[0], "PASSWORD_RECOVERED", "user", user[0], {})
                db.commit(); return True
            except Exception:
                db.rollback(); raise

    def change_password(self, user_id: str, salt: str, password_hash: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if not db.execute("SELECT 1 FROM users WHERE id=? AND status='ACTIVE'", (user_id,)).fetchone():
                    raise KeyError(user_id)
                db.execute("UPDATE users SET salt=?,password_hash=?,password_changed_at=? WHERE id=?", (salt, password_hash, now, user_id))
                db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now, user_id))
                self._record_security_event_db(db, f"tenant:{user_id}", user_id, "PASSWORD_CHANGED", "user", user_id, {})
                db.commit()
            except Exception:
                db.rollback(); raise

    def list_sessions(self, user_id: str) -> list[dict]:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id,created_at,last_seen_at,expires_at,revoked_at,user_agent_sha256,client_ip_hash FROM sessions WHERE user_id=? ORDER BY created_at DESC", (user_id,)).fetchall()
        return [{"session_id": r[0], "created_at": r[1], "last_seen_at": r[2], "expires_at": r[3], "revoked_at": r[4], "active": not r[4] and r[3] > now,
                 "user_agent_sha256": r[5], "client_ip_hash": r[6]} for r in rows]

    def create_session(self, session_id: str, user_id: str, token_hash: str, expires_at: str,
                       user_agent_sha256: str | None = None, client_ip_hash: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO sessions(id,user_id,token_hash,expires_at,created_at,revoked_at,last_seen_at,user_agent_sha256,client_ip_hash) VALUES(?,?,?,?,?,NULL,?,?,?)", (session_id, user_id, token_hash, expires_at, now, now, user_agent_sha256, client_ip_hash))

    def get_session(self, session_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,user_id,token_hash,expires_at,created_at,revoked_at,last_seen_at FROM sessions WHERE id=?", (session_id,)).fetchone()
        return {"id": row[0], "user_id": row[1], "token_hash": row[2], "expires_at": row[3], "created_at": row[4], "revoked_at": row[5], "last_seen_at": row[6]} if row else None

    def touch_session(self, session_id: str) -> None:
        """Update session activity at most once every five minutes."""
        now = datetime.now(timezone.utc).isoformat()
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE sessions SET last_seen_at=? WHERE id=? AND revoked_at IS NULL AND (last_seen_at IS NULL OR last_seen_at<?)",
                       (now, session_id, cutoff))

    def revoke_session(self, session_id: str, user_id: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE sessions SET revoked_at=? WHERE id=? AND user_id=? AND revoked_at IS NULL", (now, session_id, user_id)).rowcount
            if changed:
                self._record_security_event_db(db, f"tenant:{user_id}", user_id, "SESSION_REVOKED", "session", session_id, {})
        return bool(changed)

    def revoke_all_sessions(self, user_id: str, except_session_id: str | None = None) -> int:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if except_session_id:
                    changed = db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL AND id<>?", (now, user_id, except_session_id)).rowcount
                else:
                    changed = db.execute("UPDATE sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now, user_id)).rowcount
                self._record_security_event_db(db, f"tenant:{user_id}", user_id, "SESSIONS_REVOKED", "user", user_id, {"revoked_count": int(changed)})
                db.commit(); return int(changed)
            except Exception:
                db.rollback(); raise

    @staticmethod
    def _job_dict(row) -> dict:
        if not row:
            raise KeyError("job")
        item = {
            "id": row[0], "task_id": row[1], "status": row[2], "attempts": row[3],
            "idempotency_key": row[4], "worker_id": row[5], "lease_until": row[6],
            "error": row[7], "created_at": row[8], "updated_at": row[9],
            "payload": json.loads(row[10] or "{}"), "lease_token": row[11],
            "lease_generation": row[12], "heartbeat_at": row[13],
            "run_after": row[14], "max_attempts": row[15], "tenant_id": row[16] if len(row) > 16 else None,
            "cancel_requested": bool(row[17]) if len(row) > 17 else False,
            "pause_requested": bool(row[18]) if len(row) > 18 else False,
            "dead_lettered_at": row[19] if len(row) > 19 else None,
            "completed_at": row[20] if len(row) > 20 else None,
            "started_at": row[21] if len(row) > 21 else None,
            "max_runtime_seconds": row[22] if len(row) > 22 else None,
        }
        return JobRecord.model_validate(item).model_dump(mode="json", exclude_none=True)

    _JOB_SELECT = "SELECT id,task_id,status,attempts,idempotency_key,worker_id,lease_until,error,created_at,updated_at,payload_json,lease_token,lease_generation,heartbeat_at,run_after,max_attempts,tenant_id,cancel_requested,pause_requested,dead_lettered_at,completed_at,started_at,max_runtime_seconds FROM jobs"

    def enqueue_job(self, task_id: str, idempotency_key: str, payload: dict | None = None,
                    max_attempts: int = 5) -> dict:
        """Durably enqueue an idempotent job. Repeated keys return the original job."""
        now = datetime.now(timezone.utc).isoformat()
        job_id = "job_" + hashlib.sha256(f"{task_id}:{idempotency_key}".encode()).hexdigest()[:20]
        payload_json = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"))
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if self.backend == "postgresql":
                    # Serialize short quota/idempotency checks across API replicas.
                    db.execute("SELECT pg_advisory_xact_lock(1330662992, 22)")
                task = db.execute("SELECT tenant_id FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not task:
                    raise KeyError(task_id)
                existing_key = db.execute("SELECT id FROM jobs WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                active = db.execute("SELECT COUNT(*) FROM jobs WHERE tenant_id=? AND status IN ('QUEUED','RUNNING','RETRY_WAIT')", (task[0],)).fetchone()[0]
                task_active = db.execute("SELECT COUNT(*) FROM jobs WHERE task_id=? AND status IN ('QUEUED','RUNNING','RETRY_WAIT')", (task_id,)).fetchone()[0]
                max_task_active = int(__import__("os").environ.get("PROBATUM_MAX_TASK_CONCURRENCY", "3"))
                if not existing_key and int(task_active) >= max_task_active:
                    raise StorageLimitExceeded("task concurrency limit reached")
                tenant_queue_limit = int(__import__("os").environ.get("PROBATUM_MAX_TENANT_QUEUED_JOBS", "1000"))
                global_queue_limit = int(__import__("os").environ.get("PROBATUM_MAX_GLOBAL_QUEUED_JOBS", "10000"))
                global_active = db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('QUEUED','RUNNING','RETRY_WAIT')").fetchone()[0]
                if not existing_key and int(active) >= tenant_queue_limit:
                    raise StorageLimitExceeded("tenant durable job queue limit reached")
                if not existing_key and int(global_active) >= global_queue_limit:
                    raise StorageLimitExceeded("global durable job queue limit reached")
                max_runtime = max(30, min(int(__import__("os").environ.get("PROBATUM_MAX_JOB_RUNTIME_SECONDS", "7200")), 7 * 24 * 3600))
                if not existing_key:
                    self._consume_usage_db(db, str(task[0]), self._task_owner_db(db, task_id), "job_enqueues", count=1)
                cur = db.execute("INSERT OR IGNORE INTO jobs(id,task_id,status,attempts,idempotency_key,created_at,updated_at,payload_json,max_attempts,run_after,tenant_id,max_runtime_seconds) VALUES(?,?, 'QUEUED',0,?,?,?,?,?,?,?,?)",
                           (job_id, task_id, idempotency_key, now, now, payload_json, max_attempts, now, task[0], max_runtime))
                row = db.execute(self._JOB_SELECT + " WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if row and row[1] != task_id:
                    raise Conflict("job idempotency key belongs to another task")
                if row and json.loads(row[10] or "{}") != (payload or {}):
                    # Never let a retry silently change the intent of an already queued operation.
                    if row[2] in ("QUEUED", "RUNNING", "RETRY_WAIT"):
                        raise Conflict("job idempotency key was reused with a different payload")
                if cur.rowcount == 1:
                    self._record_job_event(db, job_id, task_id, str(task[0]), "QUEUED", details={"idempotency_key_sha256": hashlib.sha256(idempotency_key.encode()).hexdigest()})
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self._job_dict(row)

    def claim_job(self, worker_id: str, lease_seconds: int = 90, job_id: str | None = None,
                  force_due: bool = False) -> dict | None:
        """Atomically claim one due job; expired RUNNING leases are reclaimable.

        A fresh lease token fences off the previous worker from heartbeat/complete calls.
        Execution is at-least-once: task nodes must remain idempotent and checkpointed.
        """
        import uuid
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        lease_until = (now_dt + timedelta(seconds=max(15, lease_seconds))).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if self.backend == "postgresql":
                    # A short transaction-scoped lock makes the worker capacity
                    # calculation atomic across independent API/worker replicas.
                    db.execute("SELECT pg_advisory_xact_lock(1330662992, 23)")
                db.execute("UPDATE jobs SET status='FAILED',error='worker lease expired after maximum attempts',worker_id=NULL,lease_token=NULL,lease_until=NULL,dead_lettered_at=?,completed_at=?,updated_at=? WHERE status='RUNNING' AND (lease_until IS NULL OR lease_until<=?) AND attempts>=max_attempts",
                           (now, now, now, now))
                db.execute("UPDATE jobs SET status='CANCELLED',completed_at=?,updated_at=? WHERE status IN ('QUEUED','RETRY_WAIT') AND cancel_requested=1", (now, now))
                if self.backend == "postgresql":
                    runtime_sql = ("UPDATE jobs SET cancel_requested=1,error='maximum execution time exceeded',updated_at=? "
                                   "WHERE status='RUNNING' AND started_at IS NOT NULL AND "
                                   "CAST(started_at AS timestamptz) + max_runtime_seconds * INTERVAL '1 second' <= CAST(? AS timestamptz)")
                else:
                    runtime_sql = ("UPDATE jobs SET cancel_requested=1,error='maximum execution time exceeded',updated_at=? "
                                   "WHERE status='RUNNING' AND started_at IS NOT NULL AND "
                                   "julianday(started_at) + (max_runtime_seconds / 86400.0) <= julianday(?)")
                db.execute(runtime_sql, (now, now))
                max_workers = max(1, int(__import__("os").environ.get("PROBATUM_MAX_WORKER_CONCURRENCY", "50")))
                active_workers = int(db.execute("SELECT COUNT(*) FROM jobs WHERE status='RUNNING' AND lease_until>?", (now,)).fetchone()[0])
                if active_workers >= max_workers and not job_id:
                    db.commit()
                    return None
                db.execute("UPDATE jobs SET status='PAUSED',updated_at=? WHERE status IN ('QUEUED','RETRY_WAIT') AND pause_requested=1", (now,))
                if force_due:
                    where = "((status IN ('QUEUED','RETRY_WAIT') AND cancel_requested=0 AND pause_requested=0) OR (status='RUNNING' AND (lease_until IS NULL OR lease_until<=?))) AND attempts<max_attempts"
                    args: list = [now]
                else:
                    where = "((status IN ('QUEUED','RETRY_WAIT') AND cancel_requested=0 AND pause_requested=0 AND (run_after IS NULL OR run_after<=?)) OR (status='RUNNING' AND (lease_until IS NULL OR lease_until<=?))) AND attempts<max_attempts"
                    args = [now, now]
                if job_id:
                    where += " AND id=?"; args.append(job_id)
                claim_sql = self._JOB_SELECT + f" WHERE {where} ORDER BY created_at,id LIMIT 1"
                if self.backend == "postgresql":
                    claim_sql += " FOR UPDATE SKIP LOCKED"
                row = db.execute(claim_sql, args).fetchone()
                if not row:
                    db.commit()
                    return None
                token = uuid.uuid4().hex
                generation = int(row[12] or 0) + 1
                db.execute("UPDATE jobs SET status='RUNNING',attempts=attempts+1,worker_id=?,lease_token=?,lease_generation=?,lease_until=?,heartbeat_at=?,started_at=COALESCE(started_at,?),error=NULL,updated_at=? WHERE id=?",
                           (worker_id, token, generation, lease_until, now, now, now, row[0]))
                claimed = db.execute(self._JOB_SELECT + " WHERE id=?", (row[0],)).fetchone()
                self._record_job_event(db, claimed[0], claimed[1], str(claimed[16]), "LEASE_CLAIMED", worker_id, generation,
                                       {"attempt": int(claimed[3]), "lease_until": lease_until})
                db.commit()
                return self._job_dict(claimed)
            except Exception:
                db.rollback()
                raise

    def worker_lease(self, job_id: str) -> WorkerLease:
        """Return the active fenced lease as a canonical contract."""
        job = self._job_dict(self._job_row(job_id))
        if job.get("status") != "RUNNING" or not job.get("lease_token") or not job.get("worker_id") or not job.get("lease_until"):
            raise Conflict("job has no active worker lease")
        return WorkerLease(job_id=job_id, worker_id=job["worker_id"],
                           lease_token=job["lease_token"], lease_generation=job["lease_generation"],
                           lease_until=job["lease_until"], heartbeat_at=job.get("heartbeat_at"))

    def _job_row(self, job_id: str):
        with closing(self._connect()) as db:
            row = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise KeyError(job_id)
        return row

    def heartbeat_job(self, job_id: str, worker_id: str, lease_token: str, lease_seconds: int = 90) -> bool:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        until = (now_dt + timedelta(seconds=max(15, lease_seconds))).isoformat()
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE jobs SET heartbeat_at=?,lease_until=?,updated_at=? WHERE id=? AND status='RUNNING' AND worker_id=? AND lease_token=? AND lease_until>?",
                                 (now, until, now, job_id, worker_id, lease_token, now)).rowcount
        return bool(changed)

    def holds_job_lease(self, job_id: str, worker_id: str, lease_token: str) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            row = db.execute("SELECT 1 FROM jobs WHERE id=? AND status='RUNNING' AND worker_id=? AND lease_token=? AND lease_until>?",
                             (job_id, worker_id, lease_token, now)).fetchone()
        return row is not None

    def finish_job(self, job_id: str, worker_id: str, lease_token: str, status: str,
                   error: str | None = None) -> dict:
        if status not in {"SUCCEEDED", "PAUSED", "FAILED", "CANCELLED"}:
            raise ValueError("invalid terminal job status")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed = db.execute("UPDATE jobs SET status=?,error=?,worker_id=NULL,lease_token=NULL,lease_until=NULL,completed_at=?,updated_at=? WHERE id=? AND status='RUNNING' AND worker_id=? AND lease_token=? AND lease_until>?",
                                     (status, error, now, now, job_id, worker_id, lease_token, now)).rowcount
                if not changed:
                    raise Conflict("job lease is no longer owned by this worker")
                row = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
                self._record_job_event(db, job_id, row[1], str(row[16]), "JOB_FINISHED", worker_id, row[12],
                                       {"status": status, "error_class": (error or "")[:80]})
                db.commit()
            except Exception:
                db.rollback(); raise
        return self._job_dict(row)

    def retry_job(self, job_id: str, worker_id: str, lease_token: str, error: str,
                  delay_seconds: int = 5) -> dict:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        due = (now_dt + timedelta(seconds=max(1, delay_seconds))).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(self._JOB_SELECT + " WHERE id=? AND status='RUNNING' AND worker_id=? AND lease_token=? AND lease_until>?",
                                 (job_id, worker_id, lease_token, now)).fetchone()
                if not row:
                    raise Conflict("job lease is no longer owned by this worker")
                status = "RETRY_WAIT" if row[3] < row[15] else "FAILED"
                db.execute("UPDATE jobs SET status=?,error=?,worker_id=NULL,lease_token=NULL,lease_until=NULL,run_after=?,dead_lettered_at=?,completed_at=?,updated_at=? WHERE id=?",
                           (status, error[:2000], due if status == "RETRY_WAIT" else now,
                            None if status == "RETRY_WAIT" else now, None if status == "RETRY_WAIT" else now, now, job_id))
                updated = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
                self._record_job_event(db, job_id, updated[1], str(updated[16]), "RETRY_SCHEDULED" if status == "RETRY_WAIT" else "DEAD_LETTERED", worker_id, row[12],
                                       {"attempt": row[3], "next_run_after": due if status == "RETRY_WAIT" else None, "error_class": error[:80]})
                db.commit()
            except Exception:
                db.rollback(); raise
        return self._job_dict(updated)

    def update_job(self, job_id: str, status: str, error: str | None = None, worker_id: str | None = None) -> dict:
        """Compatibility updater for legacy inline skill jobs and tests.

        New durable task workers must use claim_job/heartbeat_job/finish_job.
        """
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE jobs SET status=?,error=?,worker_id=?,attempts=attempts+CASE WHEN ?='RUNNING' THEN 1 ELSE 0 END,updated_at=? WHERE id=?",
                       (status, error, worker_id, status, now, job_id))
            row = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
        return self._job_dict(row)

    def object_record(self, object_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT object_id,storage_key,tenant_id,owner_id,kind,sha256,size_bytes,content_type,created_at,retention_until,metadata_json,status FROM object_records WHERE object_id=? AND owner_id=? AND status='ACTIVE'",
                             (object_id, owner_id)).fetchone()
        if not row:
            raise KeyError(object_id)
        return {"object_id": row[0], "key": row[1], "tenant_id": row[2], "owner_id": row[3],
                "kind": row[4], "sha256": row[5], "size_bytes": row[6], "content_type": row[7],
                "created_at": row[8], "retention_until": row[9], "metadata": json.loads(row[10] or "{}"),
                "status": row[11]}

    def read_object(self, object_id: str, owner_id: str) -> tuple[dict, bytes]:
        if not self.object_store:
            raise RuntimeError("object storage is not configured")
        record = self.object_record(object_id, owner_id)
        data = self.object_store.get(record["key"], record["tenant_id"], owner_id)
        return record, data

    def delete_object(self, object_id: str, owner_id: str) -> bool:
        if not self.object_store:
            raise RuntimeError("object storage is not configured")
        record = self.object_record(object_id, owner_id)
        deleted = self.object_store.delete(record["key"], record["tenant_id"], owner_id)
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE object_records SET status='DELETED' WHERE object_id=? AND owner_id=? AND status='ACTIVE'",
                       (object_id, owner_id))
            self._append_job_event(db, "object:" + object_id, "", record["tenant_id"], "OBJECT_DELETED",
                                   details={"sha256": record["sha256"], "deleted_at": now})
        return bool(deleted)

    @staticmethod
    def _record_job_event(db, job_id: str, task_id: str, tenant_id: str, event_type: str,
                          worker_id: str | None = None, lease_generation: int | None = None,
                          details: dict | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        body = json.dumps(redact_mapping(details or {}), sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        db.execute("INSERT INTO job_events(job_id,task_id,tenant_id,event_type,worker_id,lease_generation,details_json,details_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (job_id, task_id, tenant_id, event_type, worker_id, lease_generation, body, digest, now))

    def job_events(self, job_id: str, owner_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            task = db.execute("SELECT t.id FROM tasks t JOIN jobs j ON j.task_id=t.id WHERE j.id=?",
                              (job_id,)).fetchone()
            if not task:
                raise KeyError(job_id)
        self.authorize_task(str(task[0]), owner_id, "VIEWER")
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id,event_type,worker_id,lease_generation,details_json,details_sha256,created_at FROM job_events WHERE job_id=? ORDER BY id",
                              (job_id,)).fetchall()
        items = []
        for row in rows:
            body = row[4] or "{}"
            if hashlib.sha256(body.encode()).hexdigest() != row[5]:
                raise ValueError(f"job event {row[0]} hash mismatch")
            items.append({"sequence": row[0], "event_type": row[1], "worker_id": row[2],
                          "lease_generation": row[3], "details": json.loads(body), "created_at": row[6]})
        return items

    def request_job_control(self, job_id: str, owner_id: str, action: str) -> dict:
        if action not in {"cancel", "pause", "resume"}:
            raise ValueError("job control action must be cancel, pause or resume")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT j.id,j.task_id,j.status,j.attempts,j.idempotency_key,j.worker_id,j.lease_until,j.error,j.created_at,j.updated_at,j.payload_json,j.lease_token,j.lease_generation,j.heartbeat_at,j.run_after,j.max_attempts,j.tenant_id,j.cancel_requested,j.pause_requested,j.dead_lettered_at,j.completed_at,t.owner_id FROM jobs j JOIN tasks t ON t.id=j.task_id WHERE j.id=? AND t.owner_id=?",
                    (job_id, owner_id)).fetchone()
                if not row:
                    raise KeyError(job_id)
                status = str(row[2]); tenant_id = str(row[16] or f"tenant:{owner_id}")
                if action == "cancel":
                    if status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                        return self._job_dict(row[:21])
                    if status in {"QUEUED", "RETRY_WAIT", "PAUSED"}:
                        db.execute("UPDATE jobs SET status='CANCELLED',cancel_requested=1,worker_id=NULL,lease_token=NULL,lease_until=NULL,completed_at=?,updated_at=? WHERE id=?",
                                   (now, now, job_id))
                    else:
                        db.execute("UPDATE jobs SET cancel_requested=1,updated_at=? WHERE id=?", (now, job_id))
                    event = "CANCEL_REQUESTED"
                elif action == "pause":
                    if status in {"SUCCEEDED", "FAILED", "CANCELLED"}:
                        raise Conflict("terminal jobs cannot be paused")
                    if status in {"QUEUED", "RETRY_WAIT"}:
                        db.execute("UPDATE jobs SET status='PAUSED',pause_requested=1,updated_at=? WHERE id=?", (now, job_id))
                    else:
                        db.execute("UPDATE jobs SET pause_requested=1,updated_at=? WHERE id=?", (now, job_id))
                    event = "PAUSE_REQUESTED"
                else:
                    if status not in {"PAUSED", "PAUSED_RETRYABLE"}:
                        raise Conflict("only paused jobs can be resumed")
                    db.execute("UPDATE jobs SET status='QUEUED',pause_requested=0,cancel_requested=0,run_after=?,updated_at=?,error=NULL WHERE id=?",
                               (now, now, job_id))
                    event = "RESUME_REQUESTED"
                self._record_job_event(db, job_id, row[1], tenant_id, event, row[5], row[12], {"requested_by": owner_id})
                updated = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
                db.commit()
            except Exception:
                db.rollback(); raise
        return self._job_dict(updated)

    def job_control_state(self, job_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT cancel_requested,pause_requested,status,lease_generation FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise KeyError(job_id)
        return {"cancel_requested": bool(row[0]), "pause_requested": bool(row[1]),
                "status": row[2], "lease_generation": row[3]}

    def active_job_control_for_task(self, task_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,cancel_requested,pause_requested,status FROM jobs WHERE task_id=? AND status='RUNNING' ORDER BY updated_at DESC LIMIT 1", (task_id,)).fetchone()
        return ({"job_id": row[0], "cancel_requested": bool(row[1]), "pause_requested": bool(row[2]), "status": row[3]}
                if row else None)

    @staticmethod
    def _task_holder_db(db, task_id: str) -> tuple[str, str]:
        """Owner and tenant of the task that holds a copy (not necessarily the revoker)."""
        row = db.execute("SELECT owner_id,tenant_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        return str(row[0]), str(row[1] or f"tenant:{row[0]}")

    @staticmethod
    def _task_owner_db(db, task_id: str) -> str:
        row = db.execute("SELECT owner_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise KeyError(task_id)
        return str(row[0])

    @staticmethod
    def _consume_usage_db(db, tenant_id: str, owner_id: str, resource: str, *,
                          count: int = 0, cost_units: int = 0, bytes_used: int = 0,
                          overages: list | None = None) -> dict:
        """Atomically apply an optional tenant/user quota inside the caller transaction."""
        if min(count, cost_units, bytes_used) < 0 or not resource:
            raise ValueError("usage increments must be non-negative")
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        ceiling = _default_usage_limits().get(resource)
        if ceiling:
            # Counted separately over the platform window: a user-chosen window
            # (or switching between windows) must never reset the hard ceiling.
            start = datetime.fromtimestamp((int(now_dt.timestamp()) // ceiling[1]) * ceiling[1], timezone.utc).isoformat()
            key = (tenant_id, owner_id, "platform:" + resource, start)
            db.execute("INSERT INTO usage_counters(tenant_id,owner_id,resource,window_start,count_value,cost_units,bytes_used,updated_at) "
                       "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,owner_id,resource,window_start) DO UPDATE SET "
                       "count_value=usage_counters.count_value+excluded.count_value,cost_units=usage_counters.cost_units+excluded.cost_units,"
                       "bytes_used=usage_counters.bytes_used+excluded.bytes_used,updated_at=excluded.updated_at",
                       (*key, count, cost_units, bytes_used, now))
            total = db.execute("SELECT count_value,cost_units,bytes_used FROM usage_counters WHERE tenant_id=? AND owner_id=? AND resource=? AND window_start=?",
                               key).fetchone()
            used = int(total[2]) if resource.endswith("_bytes") else (
                int(total[1]) if resource.endswith("_cost") else int(total[0]))
            if used > int(ceiling[0]):
                message = f"{resource} platform quota exceeded ({used}>{ceiling[0]})"
                if overages is None:
                    raise StorageLimitExceeded(message)
                overages.append(message)
        limit_row = db.execute("SELECT limit_value,window_seconds,enabled FROM usage_limits WHERE tenant_id=? AND owner_id=? AND resource=?",
                               (tenant_id, owner_id, resource)).fetchone()
        defaults = _default_usage_limits()
        hard_limit = defaults.get(resource)
        window_seconds = max(1, int(limit_row[1])) if limit_row else (hard_limit[1] if hard_limit else 86400)
        epoch = int(now_dt.timestamp())
        window_epoch = (epoch // window_seconds) * window_seconds
        window_start = datetime.fromtimestamp(window_epoch, timezone.utc).isoformat()
        db.execute("INSERT INTO usage_counters(tenant_id,owner_id,resource,window_start,count_value,cost_units,bytes_used,updated_at) "
                   "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(tenant_id,owner_id,resource,window_start) DO UPDATE SET "
                   "count_value=usage_counters.count_value+excluded.count_value,cost_units=usage_counters.cost_units+excluded.cost_units,"
                   "bytes_used=usage_counters.bytes_used+excluded.bytes_used,updated_at=excluded.updated_at",
                   (tenant_id, owner_id, resource, window_start, count, cost_units, bytes_used, now))
        current = db.execute("SELECT count_value,cost_units,bytes_used FROM usage_counters WHERE tenant_id=? AND owner_id=? AND resource=? AND window_start=?",
                             (tenant_id, owner_id, resource, window_start)).fetchone()
        explicit_limit = int(limit_row[0]) if limit_row and bool(limit_row[2]) else None
        hard_value = int(hard_limit[0]) if hard_limit else None
        effective_limit = min(value for value in (explicit_limit, hard_value) if value is not None) if (explicit_limit is not None or hard_value is not None) else None
        if effective_limit is not None:
            # Quotas target the metric matching the resource name; unknown resources count operations.
            metric = int(current[2]) if resource.endswith("_bytes") or resource == "storage_bytes" else (
                int(current[1]) if resource.endswith("_cost") else int(current[0]))
            if metric > effective_limit:
                message = f"{resource} quota exceeded ({metric}>{effective_limit})"
                if overages is None:
                    raise StorageLimitExceeded(message)
                overages.append(message)
        return {"tenant_id": tenant_id, "owner_id": owner_id, "resource": resource,
                "window_start": window_start, "count": int(current[0]),
                "cost_units": int(current[1]), "bytes_used": int(current[2])}

    def consume_usage(self, tenant_id: str, owner_id: str, resource: str, *,
                      count: int = 0, cost_units: int = 0, bytes_used: int = 0,
                      already_spent: bool = False) -> dict:
        """Count usage against quotas.

        A reservation that would exceed a limit is rejected and not counted. With
        already_spent the usage has happened (provider tokens, cost): it is always
        recorded, and the limit error is raised after the commit.
        """
        overages: list[str] | None = [] if already_spent else None
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                result = self._consume_usage_db(db, tenant_id, owner_id, resource,
                    count=count, cost_units=cost_units, bytes_used=bytes_used, overages=overages)
                if owner_id != "__tenant__":
                    # Enforce a shared tenant ceiling in addition to the owner's personal ceiling.
                    self._consume_usage_db(db, tenant_id, "__tenant__", resource,
                        count=count, cost_units=cost_units, bytes_used=bytes_used, overages=overages)
                db.commit()
            except Exception:
                db.rollback(); raise
        if overages:
            raise StorageLimitExceeded(overages[0])
        return result

    def require_quota(self, tenant_id: str, owner_id: str, resource: str) -> None:
        """Refuse new spending once a limit has been reached."""
        ceiling = _default_usage_limits().get(resource)
        column = "bytes_used" if resource.endswith("_bytes") else (
            "cost_units" if resource.endswith("_cost") else "count_value")
        epoch = int(datetime.now(timezone.utc).timestamp())
        with closing(self._connect()) as db:
            for owner in dict.fromkeys((owner_id, "__tenant__")):
                row = db.execute("SELECT limit_value,window_seconds,enabled FROM usage_limits WHERE tenant_id=? AND owner_id=? AND resource=?",
                                 (tenant_id, owner, resource)).fetchone()
                checks = []  # (counter name, window seconds, limit)
                if ceiling:
                    checks.append(("platform:" + resource, ceiling[1], int(ceiling[0])))
                window = max(1, int(row[1])) if row else (ceiling[1] if ceiling else 86400)
                limits = [int(row[0])] if row and bool(row[2]) else []
                limits += [int(ceiling[0])] if ceiling else []
                if limits:
                    checks.append((resource, window, min(limits)))
                for name, seconds, limit in checks:
                    start = datetime.fromtimestamp((epoch // seconds) * seconds, timezone.utc).isoformat()
                    used = db.execute(f"SELECT {column} FROM usage_counters WHERE tenant_id=? AND owner_id=? AND resource=? AND window_start=?",
                                      (tenant_id, owner, name, start)).fetchone()
                    if (int(used[0]) if used else 0) >= limit:
                        raise StorageLimitExceeded(f"{resource} quota exceeded (limit {limit} reached)")

    def set_usage_limit(self, tenant_id: str, owner_id: str, resource: str, limit_value: int,
                        window_seconds: int = 86400) -> dict:
        defaults = _default_usage_limits()
        if resource not in defaults or limit_value < 0 or window_seconds < 1:
            raise ValueError("usage limit resource or values are invalid")
        if limit_value > defaults[resource][0] or window_seconds > 86400:
            raise ValueError("self-service usage limits cannot exceed platform hard ceilings or a one-day window")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO usage_limits(tenant_id,owner_id,resource,limit_value,window_seconds,enabled,updated_at) VALUES(?,?,?,?,?,1,?)",
                       (tenant_id, owner_id, resource, limit_value, window_seconds, now))
        return {"tenant_id": tenant_id, "owner_id": owner_id, "resource": resource,
                "limit": limit_value, "window_seconds": window_seconds, "enabled": True}

    def create_data_export(self, owner_id: str, expires_days: int = 7) -> dict:
        """Create a portable ZIP export in object storage, excluding credential material."""
        if not self.object_store:
            raise RuntimeError("data export requires configured object storage")
        if not 1 <= int(expires_days) <= 30:
            raise ValueError("data export expiry must be between 1 and 30 days")
        tenant_id = f"tenant:{owner_id}"
        now = datetime.now(timezone.utc)
        export_id = "exp_" + uuid.uuid4().hex
        expires_at = (now + timedelta(days=int(expires_days))).isoformat()
        with closing(self._connect()) as db:
            account = db.execute("SELECT id,email,created_at,status FROM users WHERE id=?", (owner_id,)).fetchone()
            task_ids = [r[0] for r in db.execute("SELECT id FROM tasks WHERE owner_id=? ORDER BY id", (owner_id,)).fetchall()]
            project_refs = [r[0] for r in db.execute("SELECT DISTINCT project_ref FROM project_sources WHERE owner_id=? ORDER BY project_ref", (owner_id,)).fetchall()]
            memory_rows = db.execute("SELECT id,owner_id,scope,label,content,tags,status,source_task_id,created_at,updated_at,last_verified_at,expires_at,version,scope_ref,provenance_json,freshness_ttl_days,tenant_id FROM memories WHERE owner_id=? ORDER BY created_at,id", (owner_id,)).fetchall()
            conflicts = db.execute("SELECT id,new_memory_id,existing_memory_id,new_memory_version,existing_memory_version,relation,status,similarity,rationale,model_identity,created_at,resolved_at FROM memory_conflicts WHERE owner_id=? ORDER BY created_at,id", (owner_id,)).fetchall()
            tool_action_events = db.execute("SELECT task_id,action_id,status,action_json,action_sha256,created_at FROM tool_action_events WHERE task_id IN (SELECT id FROM tasks WHERE owner_id=?) ORDER BY id", (owner_id,)).fetchall()
            tool_grant_events = db.execute("SELECT grant_id,task_id,event_type,grant_json,grant_sha256,created_at FROM tool_grant_events WHERE task_id IN (SELECT id FROM tasks WHERE owner_id=?) ORDER BY id", (owner_id,)).fetchall()
        if account is None:
            raise KeyError(owner_id)

        def rows_for(table: str, task_id: str) -> list[dict]:
            allowed = {
                "events": "seq,task_id,version,state,reason,data,at",
                "audit_events": "sequence,event_type,actor_type,actor_id,payload,previous_hash,event_hash,at",
                "jobs": "id,task_id,status,attempts,idempotency_key,error,created_at,updated_at,payload_json,lease_generation,heartbeat_at,run_after,max_attempts,tenant_id,cancel_requested,pause_requested,dead_lettered_at,completed_at,started_at,max_runtime_seconds",
                "check_results": "id,task_id,subject_artifact_id,subject_hash,result_json,result_sha256,created_at",
                "node_execution_results": "id,task_id,node_id,attempt_count,result_json,result_sha256,created_at",
                "review_requests": "id,task_id,owner_id,review_type,status,title,instructions,snapshot_json,snapshot_sha256,idempotency_key,task_version,contract_version,plan_id,artifact_id,created_at,updated_at,resolved_at,resolved_by,decision,comment,version,tenant_id",
                "skills": "id,task_id,name,status,manifest,at",
                "searches": "task_id,query,at",
                "task_controls": "task_id,owner_id,pause_requested,title,instructions,reason,requested_at,updated_at,version",
                "tool_call_idempotency": "tenant_id,task_id,tool_id,idempotency_key,request_sha256,status,action_id,attempt_count,response_json,response_sha256,started_at,updated_at",
                "tool_rate_windows": "tenant_id,task_id,tool_id,window_start,call_count,cost_units,updated_at",
            }
            columns = allowed[table]
            with closing(self._connect()) as db:
                return [dict(zip(columns.split(","), row)) for row in db.execute(
                    f"SELECT {columns} FROM {table} WHERE task_id=? ORDER BY 1", (task_id,)).fetchall()]

        task_exports = []
        for task_id in task_ids:
            task = self.get_task(task_id, owner_id)
            task_exports.append({
                "task": task,
                "sources": self.sources(task_id, with_text=True),
                "artifacts": self.artifacts(task_id, latest_only=False),
                "records": {name: rows_for(name, task_id) for name in (
                    "events", "audit_events", "jobs", "check_results", "node_execution_results",
                    "review_requests", "skills", "searches", "task_controls",
                    "tool_call_idempotency", "tool_rate_windows")},
            })
        project_sources = [source for project_ref in project_refs
                           for source in self.project_sources(owner_id, project_ref, include_text=True)]
        memory_export = [{
            "id": r[0], "owner_id": r[1], "scope": r[2], "label": r[3], "content": r[4],
            "tags": json.loads(r[5] or "[]"), "status": r[6], "source_task_id": r[7],
            "created_at": r[8], "updated_at": r[9], "last_verified_at": r[10],
            "expires_at": r[11], "version": r[12], "scope_ref": r[13],
            "provenance": json.loads(r[14] or "{}"), "freshness_ttl_days": r[15], "tenant_id": r[16],
        } for r in memory_rows]
        export = {
            "manifest": {"schema_version": "1.0", "export_id": export_id, "created_at": now.isoformat(),
                         "expires_at": expires_at, "tenant_id": tenant_id,
                         "included": ["account profile", "tasks", "sources", "artifacts", "task records",
                                      "project sources", "memories", "memory conflicts", "tool action and grant audit ledgers"],
                         "excluded": ["password hashes", "password salts", "session tokens and hashes", "worker leases and lease tokens"]},
            "account": {"user_id": account[0], "email": account[1], "created_at": account[2], "status": account[3]},
            "tasks": task_exports,
            "project_sources": project_sources,
            "memories": memory_export,
            "memory_conflicts": [dict(zip(("id", "new_memory_id", "existing_memory_id", "new_memory_version",
                "existing_memory_version", "relation", "status", "similarity", "rationale", "model_identity",
                "created_at", "resolved_at"), r)) for r in conflicts],
            "tool_action_events": [dict(zip(("task_id", "action_id", "status", "action_json", "action_sha256", "created_at"), r)) for r in tool_action_events],
            "tool_grant_events": [dict(zip(("grant_id", "task_id", "event_type", "grant_json", "grant_sha256", "created_at"), r)) for r in tool_grant_events],
        }
        def encode(value):
            # Fail loudly: str() would silently write a Python repr into the export.
            if hasattr(value, "model_dump"):
                return value.model_dump(mode="json")
            if isinstance(value, (datetime, date)):
                return value.isoformat()
            if isinstance(value, Decimal):
                return str(value)
            raise TypeError(f"cannot export {type(value).__name__}")

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("manifest.json", json.dumps(export["manifest"], indent=2, sort_keys=True))
            zf.writestr("account.json", json.dumps(export["account"], indent=2, sort_keys=True))
            zf.writestr("tasks.json", json.dumps(export["tasks"], indent=2, sort_keys=True, default=encode))
            zf.writestr("project_sources.json", json.dumps(export["project_sources"], indent=2, sort_keys=True, default=encode))
            zf.writestr("memories.json", json.dumps(export["memories"], indent=2, sort_keys=True, default=encode))
            zf.writestr("memory_conflicts.json", json.dumps(export["memory_conflicts"], indent=2, sort_keys=True, default=encode))
            zf.writestr("tool_action_events.json", json.dumps(export["tool_action_events"], indent=2, sort_keys=True, default=encode))
            zf.writestr("tool_grant_events.json", json.dumps(export["tool_grant_events"], indent=2, sort_keys=True, default=encode))
        payload = archive.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        record = self.object_store.put(tenant_id, owner_id, "data-export", payload,
            content_type="application/zip", metadata={"export_id": export_id}, retention_until=expires_at)
        try:
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                self._persist_object_record(db, record)
                db.execute("INSERT INTO data_exports(export_id,tenant_id,owner_id,status,object_key,sha256,size_bytes,created_at,expires_at,error) VALUES(?,?,?,'READY',?,?,?,?,?,NULL)",
                    (export_id, tenant_id, owner_id, record.key, digest, len(payload), now.isoformat(), expires_at))
                db.commit()
        except Exception:
            try: self.object_store.delete(record.key, tenant_id, owner_id)
            except Exception: pass
            raise
        return {"export_id": export_id, "status": "READY", "object_id": record.object_id,
                "sha256": digest, "size_bytes": len(payload), "created_at": now.isoformat(),
                "expires_at": expires_at, "download_path": f"/objects/{record.object_id}"}

    def data_export_for_owner(self, export_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT e.export_id,e.status,e.sha256,e.size_bytes,e.created_at,e.expires_at,o.object_id "
                "FROM data_exports e LEFT JOIN object_records o ON o.storage_key=e.object_key "
                "AND o.owner_id=e.owner_id AND o.status='ACTIVE' WHERE e.export_id=? AND e.owner_id=?",
                (export_id, owner_id)).fetchone()
        if not row:
            raise KeyError(export_id)
        return {"export_id": row[0], "status": row[1], "sha256": row[2], "size_bytes": row[3],
                "created_at": row[4], "expires_at": row[5], "object_id": row[6],
                "download_path": f"/objects/{row[6]}" if row[6] else None}

    # Every retained ledger column that can carry user text. Rows, ordering,
    # identifiers and recorded hashes stay; only the content is replaced.
    ERASABLE_LEDGERS = {
        "events": ("reason", "data"), "audit_events": ("payload",),
        "artifacts": ("content", "source_refs_json"), "check_results": ("result_json",),
        "node_execution_results": ("result_json",), "job_events": ("details_json",),
        "tool_action_events": ("action_json",), "tool_grant_events": ("grant_json",),
    }

    def _erase_task_content_db(self, db, task_ids: list[str], erasure_id: str) -> int:
        """Redact ledger content inside the caller's transaction.

        The update guard is lifted and restored within that transaction, so a
        failure rolls both back and no other writer sees it lifted.
        """
        if not task_ids:
            return 0
        tombstone = json.dumps({"erased": erasure_id}, separators=(",", ":"))
        changed = 0
        for table, columns in self.ERASABLE_LEDGERS.items():
            trigger = f"{table}_no_update"
            saved = None
            if self.backend == "postgresql":
                db.execute(f"ALTER TABLE {table} DISABLE TRIGGER {trigger}")
            else:
                saved = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trigger,)).fetchone()
                if saved:
                    db.execute(f"DROP TRIGGER {trigger}")
            values = tuple("[]" if column == "source_refs_json" else tombstone for column in columns)
            assignments = ",".join(f"{column}=?" for column in columns)
            for task_id in task_ids:
                cur = db.execute(f"UPDATE {table} SET {assignments} WHERE task_id=?", (*values, task_id))
                changed += max(0, int(cur.rowcount))
            if self.backend == "postgresql":
                db.execute(f"ALTER TABLE {table} ENABLE TRIGGER {trigger}")
            elif saved:
                db.execute(saved[0])
        return changed

    def erase_orphaned_history(self, *, apply: bool = False) -> dict:
        """Redact ledgers of tasks deleted before erasure covered them."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                query = " UNION ".join(
                    f"SELECT task_id FROM {table} WHERE task_id NOT IN (SELECT id FROM tasks)"
                    for table in self.ERASABLE_LEDGERS)
                task_ids = [str(r[0]) for r in db.execute(query).fetchall() if r[0]]
                rows = self._erase_task_content_db(db, task_ids, "backfill") if apply else 0
                db.commit()
            except Exception:
                db.rollback(); raise
        return {"deleted_tasks": len(task_ids), "rows_redacted": rows, "applied": apply}

    def clean_leaked_copies(self, *, apply: bool = False, include_cross_account: bool = False) -> dict:
        """Find source copies left behind by the old revocation and sharing rules.

        "revoked": an ancestor was revoked but the copy kept its text.
        "member_memory": another user's memory saved into the holder's task.
        "unverified_memory": a snapshot of a since-deleted memory in a shared
        workspace; it may be the owner's or a member's.
        "cross_account": copied between accounts with no revocation. Stored data
        cannot distinguish a viewer's copy from a member adding their own
        material, so these are redacted only when explicitly requested.
        """
        objects: list[tuple[str, str, str]] = []
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = {(str(r[0]), int(r[1])): r for r in db.execute(
                    "SELECT s.task_id,s.id,s.kind,s.status,s.metadata_json,s.flags,s.storage_ref,t.owner_id "
                    "FROM sources s JOIN tasks t ON t.id=s.task_id").fetchall()}
                task_revoked = {(str(r[0]), int(r[1])) for r in db.execute(
                    "SELECT source_task_id,source_source_id FROM source_revocations").fetchall()}
                project_revoked = {str(r[0]) for r in db.execute(
                    "SELECT project_source_id FROM project_source_revocations").fetchall()}
                project_revoked |= {str(r[0]) for r in db.execute(
                    "SELECT id FROM project_sources WHERE status='REVOKED'").fetchall()}

                def provenance(row) -> dict:
                    try:
                        return json.loads(row[4] or "{}").get("source_provenance") or {}
                    except (TypeError, ValueError, AttributeError):
                        return {}

                def classify(key) -> str | None:
                    cross, seen = False, set()
                    row = rows[key]
                    while row is not None and key not in seen:
                        seen.add(key)
                        origin = provenance(row)
                        if row[2] == "project_library":
                            if str(origin.get("project_source_id")) in project_revoked:
                                return "revoked"
                            break
                        if row[2] != "task_history_snapshot":
                            break
                        try:
                            parent_key = (str(origin["source_task_id"]), int(origin["source_task_source_id"]))
                        except (KeyError, TypeError, ValueError):
                            break
                        parent = rows.get(parent_key)
                        if parent_key in task_revoked or (parent is not None and parent[3] == "REVOKED"):
                            return "revoked"
                        # A vanished origin cannot belong to the holder's own task history.
                        cross = cross or (parent is None and db.execute(
                            "SELECT 1 FROM tasks WHERE id=? AND owner_id=?", (parent_key[0], row[7])).fetchone() is None)
                        cross = cross or (parent is not None and parent[7] != row[7])
                        key, row = parent_key, parent
                    return "cross_account" if cross else None

                memory_owners = {str(r[0]): str(r[1]) for r in db.execute("SELECT id,owner_id FROM memories").fetchall()}
                # Workspaces that have ever had someone besides their owner.
                shared_tenants = {str(r[0]) for r in db.execute(
                    "SELECT tenant_id FROM tenant_membership_events UNION SELECT tenant_id FROM tenant_memberships "
                    "WHERE 'tenant:' || user_id != tenant_id").fetchall()}

                def memory_reason(row) -> str | None:
                    try:
                        snapshot = json.loads(row[4] or "{}").get("memory_provenance")
                    except (TypeError, ValueError, AttributeError):
                        return None
                    if not snapshot:
                        return None
                    owner = memory_owners.get(str(snapshot.get("memory_id")))
                    if owner is not None:
                        return "member_memory" if owner != str(row[7]) else None
                    return "unverified_memory" if f"tenant:{row[7]}" in shared_tenants else None

                found = []
                for key, row in rows.items():
                    if row[3] != "REVOKED":
                        reason = classify(key) if row[2] in ("task_history_snapshot", "project_library") else None
                        if reason != "revoked":
                            reason = memory_reason(row) or reason
                        if reason:
                            found.append({"task_id": key[0], "source_id": key[1],
                                          "holder": str(row[7]), "reason": reason})
                chosen = [x for x in found if x["reason"] in ("revoked", "member_memory") or include_cross_account] if apply else []
                now = datetime.now(timezone.utc).isoformat()
                for item in chosen:
                    task_id, source_id = item["task_id"], item["source_id"]
                    row = rows[(task_id, source_id)]
                    meta, flags = json.loads(row[4] or "{}"), json.loads(row[5] or "[]")
                    meta["source_revocation"] = {"revoked_at": now, "cleanup_reason": item["reason"]}
                    if "source_revoked" not in flags:
                        flags.append("source_revoked")
                    if row[6]:
                        holder, tenant = self._task_holder_db(db, task_id)
                        objects.append((str(row[6]), tenant, holder))
                        db.execute("UPDATE object_records SET status='DELETION_PENDING' WHERE storage_key=? AND owner_id=?",
                                   (row[6], holder))
                    db.execute("UPDATE sources SET text='',status='REVOKED',flags=?,metadata_json=? WHERE id=? AND task_id=?",
                               (json.dumps(flags), json.dumps(meta, sort_keys=True), source_id, task_id))
                    db.execute("DELETE FROM source_embeddings WHERE source_key IN (?,?)",
                               (f"TASK:{task_id}:{source_id}", f"HISTORY:{task_id}:{source_id}"))
                    self._append_event_db(db, task_id, "HISTORICAL_SOURCE_COPY_REVOKED", "SYSTEM", "leak_cleanup",
                                          {"target_source_id": source_id, "cleanup_reason": item["reason"]})
                db.commit()
            except Exception:
                db.rollback(); raise
        if self.object_store:
            for key, tenant, holder in objects:
                try:
                    self.object_store.delete(key, tenant, holder)
                    with closing(self._connect()) as db, db:
                        db.execute("UPDATE object_records SET status='DELETED' WHERE storage_key=? AND owner_id=?", (key, holder))
                except Exception:
                    pass  # stays DELETION_PENDING for the retention sweep
        return {"found": found, "redacted": len(chosen), "applied": apply,
                "tasks_with_outputs_to_review": sorted({x["task_id"] for x in found})}

    def delete_user_data(self, owner_id: str, *, confirmation_email: str) -> dict:
        """Delete a single-owner workspace; immutable audit ledgers remain as disclosed tombstones."""
        account = self.user_by_id(owner_id)
        if not account or str(account.get("email", "")).casefold() != str(confirmation_email).strip().casefold():
            raise PermissionError("account email confirmation does not match")
        tenant_id = f"tenant:{owner_id}"
        task_owned_tables = ("sources", "skills", "searches", "review_requests", "task_controls",
                             "tool_call_idempotency", "tool_rate_windows")
        with closing(self._connect()) as db:
            members = db.execute("SELECT user_id FROM tenant_memberships WHERE tenant_id=? AND status='ACTIVE'", (tenant_id,)).fetchall()
            if any(str(member[0]) != owner_id for member in members):
                raise Conflict("workspace has additional active members; tenant deletion requires an explicit admin workflow")
            task_ids = [str(r[0]) for r in db.execute("SELECT id FROM tasks WHERE owner_id=?", (owner_id,)).fetchall()]
            project_source_ids = [str(r[0]) for r in db.execute("SELECT id FROM project_sources WHERE owner_id=?", (owner_id,)).fetchall()]
            object_rows = db.execute("SELECT object_id,storage_key,tenant_id,owner_id FROM object_records WHERE owner_id=? AND status IN ('ACTIVE','DELETION_PENDING')", (owner_id,)).fetchall()
            export_ids = [str(r[0]) for r in db.execute("SELECT export_id FROM data_exports WHERE owner_id=?", (owner_id,)).fetchall()]
            skill_ids = [str(r[0]) for r in db.execute("SELECT id FROM skills WHERE task_id IN (SELECT id FROM tasks WHERE owner_id=?)", (owner_id,)).fetchall()]
        deletion_id = "del_" + uuid.uuid4().hex
        retained = ["deletion_records (account-erasure receipt)",
                    "operational_alerts (only non-account operational alerts; task-fingerprinted alerts for the deleted account are purged)",
                    "events, audit_events, artifacts, check_results, node_execution_results, job_events, tool_action_events and tool_grant_events (rows, task ids, timestamps and content hashes remain; their content is erased)",
                    "security_events and tenant_membership_events (append-only security history; internal random user/tenant identifiers and redacted event metadata remain, while email addresses and credentials are removed)",
                    "auth_attempt_events (short-lived HMAC-keyed rate-limit events; no raw email or IP address)",
                    "source_revocations and project_source_revocations (hash-only revocation evidence)",
                    "copies of your shared project sources that other users saved into their own tasks (they remain readable there; revoke a source before deleting the account to redact them)"]
        counts: dict[str, int] = {"tasks": len(task_ids), "objects": len(object_rows)}
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                counts["ledger_rows_redacted"] = self._erase_task_content_db(db, task_ids, deletion_id)
                for task_id in task_ids:
                    db.execute("DELETE FROM source_embeddings WHERE source_key LIKE ? OR source_key LIKE ?",
                               (f"TASK:{task_id}:%", f"HISTORY:{task_id}:%"))
                    for table in task_owned_tables:
                        cur = db.execute(f"DELETE FROM {table} WHERE task_id=?", (task_id,))
                        counts[table] = counts.get(table, 0) + max(0, int(cur.rowcount))
                if task_ids:
                    placeholders = ",".join("?" for _ in task_ids)
                    cur = db.execute(f"DELETE FROM operational_alerts WHERE fingerprint IN ({placeholders})", tuple(task_ids))
                    counts["operational_alerts"] = max(0, int(cur.rowcount))
                for skill_id in skill_ids:
                    cur = db.execute("DELETE FROM skill_versions WHERE skill_id=?", (skill_id,))
                    counts["skill_versions"] = counts.get("skill_versions", 0) + max(0, int(cur.rowcount))
                for project_source_id in project_source_ids:
                    db.execute("DELETE FROM source_embeddings WHERE source_key=?", (f"PROJECT:{project_source_id}",))
                for table, sql, args in (
                    ("memory_embeddings", "DELETE FROM memory_embeddings WHERE memory_id IN (SELECT id FROM memories WHERE owner_id=?)", (owner_id,)),
                    ("memories", "DELETE FROM memories WHERE owner_id=?", (owner_id,)),
                    ("memory_conflicts", "DELETE FROM memory_conflicts WHERE owner_id=?", (owner_id,)),
                    ("project_sources", "DELETE FROM project_sources WHERE owner_id=?", (owner_id,)),
                    ("usage_counters", "DELETE FROM usage_counters WHERE owner_id=? OR (tenant_id=? AND owner_id='__tenant__')", (owner_id, tenant_id)),
                    ("usage_limits", "DELETE FROM usage_limits WHERE owner_id=? OR (tenant_id=? AND owner_id='__tenant__')", (owner_id, tenant_id)),
                    ("usage_attributions", "DELETE FROM usage_attributions WHERE owner_id=? OR tenant_id=?", (owner_id, tenant_id)),
                    ("task_budget_counters", "DELETE FROM task_budget_counters WHERE task_id IN (SELECT id FROM tasks WHERE owner_id=?)", (owner_id,)),
                    ("retention_policies", "DELETE FROM retention_policies WHERE owner_id=?", (owner_id,)),
                    ("sessions", "DELETE FROM sessions WHERE user_id=?", (owner_id,)),
                    ("password_recovery_codes", "DELETE FROM password_recovery_codes WHERE user_id=?", (owner_id,)),
                    ("project_memberships", "DELETE FROM project_memberships WHERE project_owner_id=? OR user_id=?", (owner_id, owner_id)),
                    ("tenant_memberships", "DELETE FROM tenant_memberships WHERE tenant_id=? OR user_id=?", (tenant_id, owner_id)),
                    ("jobs", "DELETE FROM jobs WHERE task_id IN (SELECT id FROM tasks WHERE owner_id=?)", (owner_id,)),
                    ("tasks", "DELETE FROM tasks WHERE owner_id=?", (owner_id,)),
                    ("tenants", "DELETE FROM tenants WHERE id=?", (tenant_id,)),
                    ("users", "DELETE FROM users WHERE id=?", (owner_id,)),
                ):
                    cur = db.execute(sql, args)
                    counts[table] = max(0, int(cur.rowcount))
                # Invalidate any previously generated exports, while preserving a deletion receipt.
                db.execute("UPDATE data_exports SET status='REVOKED',object_key=NULL,error='account data deleted' WHERE owner_id=?", (owner_id,))
                db.execute("UPDATE object_records SET status='DELETION_PENDING' WHERE owner_id=?", (owner_id,))
                result_material = json.dumps({"deletion_id": deletion_id, "tenant_id": tenant_id,
                    "counts": counts, "retained_records": retained, "completed_at": now}, sort_keys=True, separators=(",", ":"))
                result_hash = hashlib.sha256(result_material.encode()).hexdigest()
                db.execute("INSERT INTO deletion_records(deletion_id,tenant_id,owner_id,scope,status,requested_at,completed_at,retained_records_json,result_sha256) VALUES(?,?,?,'USER_TENANT','COMPLETED',?,?,?,?)",
                    (deletion_id, tenant_id, owner_id, now, now, json.dumps(retained), result_hash))
                db.commit()
            except Exception:
                db.rollback(); raise
        physical_deleted = 0
        pending = 0
        if self.object_store:
            for object_id, key, object_tenant, object_owner in object_rows:
                try:
                    self.object_store.delete(key, object_tenant, object_owner)
                    physical_deleted += 1
                    with closing(self._connect()) as db, db:
                        db.execute("UPDATE object_records SET status='DELETED' WHERE object_id=?", (object_id,))
                except Exception:
                    pending += 1
        return {"deletion_id": deletion_id, "status": "COMPLETED", "deleted": counts,
                "objects_physically_deleted": physical_deleted, "objects_pending_physical_deletion": pending,
                "retained_immutable_records": retained,
                "note": "Task content, account credentials, sessions, memories, project sources and artifacts were removed, and the content of retained task ledgers was erased. Immutable operational, consent, security, membership and revocation ledgers remain as listed; their pseudonymous internal identifiers are disclosed in the deletion receipt."}

    def run_retention_sweep(self) -> dict:
        """Delete expired object payloads and invalidate expired export records."""
        if not self.object_store:
            return {"checked": 0, "deleted": 0, "pending": 0, "skipped": "object store is not configured"}
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT object_id,storage_key,tenant_id,owner_id FROM object_records "
                          "WHERE status='DELETION_PENDING' OR (status='ACTIVE' AND retention_until IS NOT NULL AND retention_until<=?) "
                          "ORDER BY retention_until LIMIT 500", (now,)).fetchall()
        deleted = pending = 0
        for object_id, key, tenant, owner in rows:
            try:
                self.object_store.delete(key, tenant, owner)
                status = "DELETED"; deleted += 1
            except Exception:
                status = "DELETION_PENDING"; pending += 1
            with closing(self._connect()) as db, db:
                db.execute("UPDATE object_records SET status=? WHERE object_id=?", (status, object_id))
        with closing(self._connect()) as db, db:
            db.execute("UPDATE data_exports SET status='EXPIRED' WHERE status='READY' AND expires_at<=?", (now,))
        return {"checked": len(rows), "deleted": deleted, "pending": pending}

    def usage_snapshot(self, tenant_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT resource,window_start,count_value,cost_units,bytes_used,updated_at FROM usage_counters WHERE tenant_id=? AND owner_id=? AND resource NOT LIKE ? ORDER BY resource,window_start DESC",
                              (tenant_id, owner_id, "platform:%")).fetchall()
            limits = db.execute("SELECT resource,limit_value,window_seconds,enabled FROM usage_limits WHERE tenant_id=? AND owner_id=? ORDER BY resource",
                                (tenant_id, owner_id)).fetchall()
        explicit = {r[0]: {"resource": r[0], "limit": r[1], "window_seconds": r[2], "enabled": bool(r[3]), "source": "USER_CONFIGURED"} for r in limits}
        effective = []
        for resource, (hard_limit, hard_window) in _default_usage_limits().items():
            user_limit = explicit.get(resource)
            effective.append({"resource": resource,
                "limit": min(hard_limit, user_limit["limit"]) if user_limit and user_limit["enabled"] else hard_limit,
                "window_seconds": user_limit["window_seconds"] if user_limit and user_limit["enabled"] else hard_window,
                "enabled": True, "source": "USER_CONFIGURED_AND_PLATFORM_CEILING" if user_limit else "PLATFORM_DEFAULT"})
        effective.extend(value for key, value in explicit.items() if key not in _default_usage_limits())
        return {"counters": [{"resource": r[0], "window_start": r[1], "count": r[2], "cost_units": r[3], "bytes_used": r[4], "updated_at": r[5]} for r in rows],
                "limits": effective}

    def register_worker(self, worker_id: str, metadata: dict | None = None) -> None:
        import socket, os
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(metadata or {}, sort_keys=True)
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO worker_registry(worker_id,hostname,process_id,status,started_at,heartbeat_at,last_error,metadata_json) VALUES(?,?,?,?,?,?,NULL,?)",
                       (worker_id, socket.gethostname(), os.getpid(), "READY", now, now, payload))

    def heartbeat_worker(self, worker_id: str, status: str = "READY", error: str | None = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE worker_registry SET status=?,heartbeat_at=?,last_error=? WHERE worker_id=?",
                       (status, now, (error or "")[:1000] or None, worker_id))

    def consume_task_budget(self, task_id: str, resource: str, amount: int | float, limit: int | float,
                            already_spent: bool = False) -> float:
        if not task_id or not resource or amount < 0 or limit < 0:
            raise ValueError("invalid task budget increment")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO task_budget_counters(task_id,resource,used_value,updated_at) VALUES(?,?,?,?) "
                           "ON CONFLICT(task_id,resource) DO UPDATE SET used_value=task_budget_counters.used_value+excluded.used_value,updated_at=excluded.updated_at",
                           (task_id, resource, float(amount), now))
                used = float(db.execute("SELECT used_value FROM task_budget_counters WHERE task_id=? AND resource=?", (task_id,resource)).fetchone()[0])
                if used > float(limit):
                    if already_spent:
                        db.commit()  # keep the record, then report the overrun
                    raise StorageLimitExceeded(f"task budget exhausted: {resource} ({used}>{limit})")
                db.commit(); return used
            except Exception:
                db.rollback(); raise

    def task_budget_usage(self, task_id: str, resource: str) -> float:
        with closing(self._connect()) as db:
            row = db.execute("SELECT used_value FROM task_budget_counters WHERE task_id=? AND resource=?", (task_id,resource)).fetchone()
        return float(row[0]) if row else 0.0

    def observe_task_budget_max(self, task_id: str, resource: str, value: int | float, limit: int | float) -> float:
        if not task_id or not resource or value < 0 or limit < 0:
            raise ValueError("invalid task budget maximum")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO task_budget_counters(task_id,resource,used_value,updated_at) VALUES(?,?,?,?) "
                           "ON CONFLICT(task_id,resource) DO UPDATE SET used_value=CASE WHEN task_budget_counters.used_value>excluded.used_value THEN task_budget_counters.used_value ELSE excluded.used_value END,updated_at=excluded.updated_at",
                           (task_id, resource, float(value), now))
                used = float(db.execute("SELECT used_value FROM task_budget_counters WHERE task_id=? AND resource=?", (task_id,resource)).fetchone()[0])
                if used > float(limit):
                    raise StorageLimitExceeded(f"task budget exhausted: {resource} ({used}>{limit})")
                db.commit(); return used
            except Exception:
                db.rollback(); raise

    def record_usage_attribution(self, *, tenant_id: str, owner_id: str, task_id: str,
                                 node_id: str | None, provider: str, model: str | None,
                                 resource: str, amount: int, unit: str) -> None:
        """Persist per-task/node/provider usage without storing prompts or outputs."""
        if resource not in {"model_calls", "model_tokens", "input_tokens", "output_tokens",
                            "cached_input_tokens", "cache_write_tokens", "provider_cost", "tool_cost"} or amount < 0 or amount > 10**15:
            raise ValueError("invalid usage attribution")
        if not tenant_id or not owner_id or not task_id or not provider or not unit:
            raise ValueError("usage attribution identity is incomplete")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO usage_attributions(id,tenant_id,owner_id,task_id,node_id,provider,model,resource,amount,unit,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uuid.uuid4().hex, str(tenant_id)[:128], str(owner_id)[:128], str(task_id)[:128],
                 str(node_id)[:128] if node_id else None, str(provider)[:128], str(model)[:128] if model else None,
                 resource, int(amount), str(unit)[:32], now))

    def task_usage_summary(self, tenant_id: str, owner_id: str, task_id: str) -> dict:
        """Return aggregate, prompt-free model usage for one owned task."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT resource,SUM(amount) FROM usage_attributions "
                "WHERE tenant_id=? AND owner_id=? AND task_id=? GROUP BY resource",
                (tenant_id, owner_id, task_id)).fetchall()
        totals = {str(resource): int(amount or 0) for resource, amount in rows}
        total_tokens = totals.get("model_tokens", 0)
        input_tokens = totals.get("input_tokens", 0)
        output_tokens = totals.get("output_tokens", 0)
        return {
            "model_calls": totals.get("model_calls", 0),
            "model_tokens": total_tokens,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": totals.get("cached_input_tokens", 0),
            "cache_write_tokens": totals.get("cache_write_tokens", 0),
            "unallocated_tokens": max(0, total_tokens - input_tokens - output_tokens),
            "provider_cost_microunits": totals.get("provider_cost", 0),
            "usage_reporting": "INPUT_OUTPUT_PROVIDER_REPORTED_WHERE_AVAILABLE; TOTAL_MAY_INCLUDE_UTF8_ESTIMATES",
        }

    def usage_attribution(self, tenant_id: str, owner_id: str, limit: int = 500) -> list[dict]:
        limit = max(1, min(int(limit), 2000))
        with closing(self._connect()) as db:
            rows = db.execute("SELECT task_id,node_id,provider,model,resource,amount,unit,created_at FROM usage_attributions WHERE tenant_id=? AND owner_id=? ORDER BY created_at DESC LIMIT ?",
                              (tenant_id, owner_id, limit)).fetchall()
        return [{"task_id":r[0],"node_id":r[1],"provider":r[2],"model":r[3],"resource":r[4],"amount":int(r[5]),"unit":r[6],"created_at":r[7]} for r in rows]

    def record_operational_alert(self, alert: dict) -> None:
        """Persist an allowlisted operator alert for visibility across API/worker processes."""
        from datetime import datetime, timezone
        from probatum.security.secrets import redact_mapping
        import json
        kind = str(alert.get("kind", ""))
        severity = str(alert.get("severity", "warning"))
        if kind not in {"stuck_task", "expired_lease", "repeated_failure", "queue_backlog", "provider_outage", "budget_exhaustion", "storage_failure", "security_event", "backup_failure"}:
            raise ValueError("unsupported operational alert")
        if severity not in {"info", "warning", "critical"}:
            raise ValueError("unsupported operational alert severity")
        details = redact_mapping(alert.get("details", {})) if isinstance(alert.get("details"), dict) else {}
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO operational_alerts(id,kind,severity,fingerprint,details_json,created_at) VALUES(?,?,?,?,?,?)",
                (str(alert.get("alert_id") or uuid.uuid4().hex), kind, severity,
                 str(alert.get("fingerprint", "global"))[:128], json.dumps(details, sort_keys=True),
                 datetime.now(timezone.utc).isoformat()))

    def operational_alerts(self, limit: int = 100) -> list[dict]:
        import json
        limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as db:
            rows = db.execute("SELECT id,kind,severity,fingerprint,details_json,created_at,acknowledged_at FROM operational_alerts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [{"alert_id":r[0], "kind":r[1], "severity":r[2], "fingerprint":r[3],
                 "details":json.loads(r[4] or "{}"), "created_at":r[5], "acknowledged_at":r[6]} for r in rows]

    def operational_job_snapshot(self, stuck_after_seconds: int = 900) -> dict:
        """Return aggregate-only queue/lease diagnostics; no task payloads or identifiers."""
        now = datetime.now(timezone.utc)
        with closing(self._connect()) as db:
            rows = db.execute("SELECT status,COUNT(*),MIN(created_at) FROM jobs GROUP BY status").fetchall()
            expired = db.execute("SELECT COUNT(*) FROM jobs WHERE status='RUNNING' AND lease_until IS NOT NULL AND lease_until<?", (now.isoformat(),)).fetchone()
            running = db.execute("SELECT COUNT(*),MIN(updated_at) FROM jobs WHERE status='RUNNING'").fetchone()
        counts = {str(row[0]): int(row[1]) for row in rows}
        oldest = None
        queued_at = next((row[2] for row in rows if row[0] in {"QUEUED", "RETRY_WAIT"} and row[2]), None)
        if queued_at:
            try: oldest = max(0.0, (now-datetime.fromisoformat(str(queued_at))).total_seconds())
            except ValueError: oldest = None
        running_age = None
        if running and running[1]:
            try: running_age = max(0.0, (now-datetime.fromisoformat(str(running[1]))).total_seconds())
            except ValueError: running_age = None
        return {"counts": counts, "queue_backlog": counts.get("QUEUED",0)+counts.get("RETRY_WAIT",0),
                "oldest_queued_seconds": oldest, "expired_leases": int(expired[0]) if expired else 0,
                "running_count": int(running[0]) if running else 0, "oldest_running_seconds": running_age,
                "stuck_after_seconds": int(stuck_after_seconds)}

    def worker_health(self, stale_after_seconds: int = 90) -> list[dict]:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)).isoformat()
        with closing(self._connect()) as db:
            rows = db.execute("SELECT worker_id,hostname,process_id,status,started_at,heartbeat_at,last_error FROM worker_registry ORDER BY worker_id").fetchall()
        return [{"worker_id": r[0], "hostname": r[1], "process_id": r[2],
                 "status": "STALE" if r[5] < cutoff else r[3], "started_at": r[4],
                 "heartbeat_at": r[5], "last_error": r[6]} for r in rows]

    def health_check(self) -> dict:
        with closing(self._connect()) as db:
            db.execute("SELECT 1").fetchone()
        object_store_ok = True if self.object_store is None else bool(self.object_store.health_check())
        return {"ok": object_store_ok, "backend": self.backend, "schema_version": self.schema_version(),
                "object_store_configured": self.object_store is not None,
                "object_store_ok": object_store_ok}

    def job(self, job_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute(self._JOB_SELECT + " WHERE id=?", (job_id,)).fetchone()
        return self._job_dict(row)

    def active_job_for_task(self, task_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute(self._JOB_SELECT + " WHERE task_id=? AND status IN ('QUEUED','RUNNING','RETRY_WAIT') ORDER BY created_at DESC LIMIT 1",
                              (task_id,)).fetchone()
        return self._job_dict(row) if row else None

    # --- Human review and approval records ---------------------------------
    @staticmethod
    def _review_dict(row) -> dict:
        if not row:
            raise KeyError("review request")
        keys = ["id", "task_id", "owner_id", "review_type", "status", "title", "instructions",
                "snapshot_sha256", "idempotency_key", "task_version", "contract_version", "plan_id",
                "artifact_id", "created_at", "updated_at", "resolved_at", "resolved_by", "decision",
                "comment", "version"]
        item = dict(zip(keys, row[:len(keys)]))
        item["snapshot"] = json.loads(row[len(keys)])
        item["tenant_id"] = f"tenant:{item['owner_id']}"
        return HumanReview.model_validate(item).model_dump(mode="json")

    _REVIEW_SELECT = ("SELECT id,task_id,owner_id,review_type,status,title,instructions,snapshot_sha256,"
                      "idempotency_key,task_version,contract_version,plan_id,artifact_id,created_at,updated_at,"
                      "resolved_at,resolved_by,decision,comment,version,snapshot_json FROM review_requests")

    def create_review_request(self, review_id: str, task_id: str, owner_id: str, review_type: str,
                              title: str, instructions: str, snapshot: dict, idempotency_key: str,
                              task_version: int = 0, contract_version: int | None = None,
                              plan_id: str | None = None, artifact_id: int | None = None) -> dict:
        """Create an immutable review snapshot; the unique key makes retries idempotent."""
        if review_type not in {"PLAN_APPROVAL", "ACTION_APPROVAL", "DELIVERABLE_REVIEW", "EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"}:
            raise ValueError("unsupported review type")
        if not title.strip() or not idempotency_key.strip():
            raise ValueError("review title and idempotency key are required")
        # Verify owner/task before opening the write transaction.
        self.get(task_id, owner_id)
        now = datetime.now(timezone.utc).isoformat()
        snapshot_json = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(snapshot_json.encode()).hexdigest()
        task_record = self.get_task(task_id, owner_id)
        HumanReview(id=review_id, task_id=task_id, tenant_id=task_record.tenant_id, owner_id=owner_id,
                    review_type=review_type, status="PENDING", title=title[:200], instructions=instructions[:4000],
                    snapshot=snapshot, snapshot_sha256=digest, idempotency_key=idempotency_key[:240],
                    task_version=int(task_version), version=1)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO review_requests(id,task_id,owner_id,review_type,status,title,instructions,"
                           "snapshot_json,snapshot_sha256,idempotency_key,task_version,contract_version,plan_id,artifact_id,"
                           "created_at,updated_at,version) VALUES(?,?,?,?, 'PENDING',?,?,?,?,?,?,?,?,?,?,?,1)",
                           (review_id, task_id, owner_id, review_type, title[:200], instructions[:4000], snapshot_json,
                            digest, idempotency_key[:240], int(task_version), contract_version, plan_id, artifact_id, now, now))
                row = db.execute(self._REVIEW_SELECT + " WHERE owner_id=? AND task_id=? AND idempotency_key=?",
                                 (owner_id, task_id, idempotency_key)).fetchone()
                if not row:
                    raise RuntimeError("review request was not persisted")
                if row[8] != idempotency_key or row[7] != digest:
                    raise Conflict("review idempotency key was reused with a different snapshot")
                created = self._review_dict(row)
                if created["id"] == review_id:
                    self._append_event_db(db, task_id, "HUMAN_REVIEW_REQUESTED", "SYSTEM", "review_manager",
                                          {"review_id": review_id, "review_type": review_type,
                                           "snapshot_sha256": digest, "idempotency_key": idempotency_key})
                db.commit()
                return created
            except Exception:
                db.rollback()
                raise

    def review_request(self, review_id: str, owner_id: str | None = None) -> dict:
        with closing(self._connect()) as db:
            if owner_id is None:
                row = db.execute(self._REVIEW_SELECT + " WHERE id=?", (review_id,)).fetchone()
            else:
                row = db.execute(self._REVIEW_SELECT + " WHERE id=? AND owner_id=?", (review_id, owner_id)).fetchone()
        if not row:
            raise KeyError(review_id)
        return self._review_dict(row)

    def human_review_record(self, review_id: str, owner_id: str | None = None) -> HumanReview:
        data = self.review_request(review_id, owner_id)
        return HumanReview.model_validate(data)

    def review_requests(self, owner_id: str, task_id: str | None = None,
                        status: str | None = None) -> list[dict]:
        query = self._REVIEW_SELECT + " WHERE owner_id=?"
        args: list = [owner_id]
        if task_id is not None:
            query += " AND task_id=?"; args.append(task_id)
        if status is not None:
            query += " AND status=?"; args.append(status)
        query += " ORDER BY created_at DESC,id"
        with closing(self._connect()) as db:
            rows = db.execute(query, args).fetchall()
        return [self._review_dict(row) for row in rows]

    def decide_review_request(self, review_id: str, owner_id: str, expected_version: int,
                              decision: str, comment: str = "") -> dict:
        if decision not in {"APPROVE", "REJECT"}:
            raise ValueError("decision must be APPROVE or REJECT")
        if len(comment) > 4000:
            raise ValueError("review comment exceeds 4,000 characters")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(self._REVIEW_SELECT + " WHERE id=? AND owner_id=?", (review_id, owner_id)).fetchone()
                if not row:
                    raise KeyError(review_id)
                current = self._review_dict(row)
                if current["status"] != "PENDING":
                    raise Conflict("review request is no longer pending")
                if current["version"] != expected_version:
                    raise Conflict("review request changed; reload it before deciding")
                if current["review_type"] in {"PLAN_APPROVAL", "EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"}:
                    task_gate = db.execute("SELECT state,version,data FROM tasks WHERE id=? AND owner_id=?",
                                           (current["task_id"], owner_id)).fetchone()
                    if not task_gate:
                        raise KeyError(current["task_id"])
                    gate_state, gate_version, gate_payload_raw = task_gate
                    gate_data = json.loads(gate_payload_raw or "{}")
                    active_field = {"PLAN_APPROVAL": "approval_review_id", "EXECUTION_INTERVENTION": "execution_review_id",
                                    "ASSURANCE_INTERVENTION": "assurance_review_id"}[current["review_type"]]
                    expected_state = "WAITING_FOR_APPROVAL" if current["review_type"] == "PLAN_APPROVAL" else "WAITING_FOR_REVIEW"
                    if gate_state != expected_state or gate_data.get(active_field) != review_id:
                        raise Conflict("the task is no longer waiting for this review")
                    reviewed = current.get("snapshot") or {}
                    current_plan = gate_data.get("plan") or {}
                    current_plan_hash = hashlib.sha256(json.dumps(current_plan, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
                    if current_plan.get("plan_id") != current.get("plan_id") or current_plan_hash != reviewed.get("plan_sha256"):
                        raise Conflict("the execution plan changed after this review was requested")
                    if current["review_type"] in {"EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"}:
                        # Intervention reviews bind both the one-state-transition window and
                        # the full immutable artifact/plan snapshot.
                        if int(gate_version) != int(current.get("task_version", 0)) + 1:
                            raise Conflict("the intervention checkpoint changed after the review was requested")
                        current_artifacts = db.execute("SELECT id,node_id,kind,version,sha256 FROM artifacts WHERE task_id=? ORDER BY id",
                                                       (current["task_id"],)).fetchall()
                        artifact_rows = [{"artifact_id": int(a[0]), "node_id": a[1], "kind": a[2],
                                          "version": int(a[3]), "sha256": a[4]} for a in current_artifacts]
                        if current["review_type"] == "EXECUTION_INTERVENTION":
                            expected_checkpoint = (reviewed.get("checkpoint") or {}).get("sha256")
                            checkpoint = {
                                "plan_id": current_plan.get("plan_id"),
                                "plan_version": current_plan.get("plan_version"),
                                "nodes": [{"id": n.get("id"), "status": n.get("status"), "attempts": n.get("attempts", 0),
                                           "artifact_id": n.get("artifact_id")} for n in current_plan.get("nodes", [])],
                                "artifacts": artifact_rows,
                            }
                        else:
                            assurance_checkpoint = reviewed.get("assurance_checkpoint") or {}
                            expected_checkpoint = assurance_checkpoint.get("sha256")
                            checkpoint = {"phase": "ASSURANCE", "stage": gate_data.get("assurance_stage"),
                                          "plan_id": current_plan.get("plan_id"),
                                          "plan_version": current_plan.get("plan_version"),
                                          "artifacts": artifact_rows}
                            if checkpoint["stage"] != assurance_checkpoint.get("stage"):
                                raise Conflict("the assurance stage changed after the review was requested")
                        checkpoint_hash = hashlib.sha256(json.dumps(checkpoint, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
                        if not expected_checkpoint or checkpoint_hash != expected_checkpoint:
                            raise Conflict("the intervention checkpoint changed after the review was requested")
                new_status = "APPROVED" if decision == "APPROVE" else "REJECTED"
                changed = db.execute("UPDATE review_requests SET status=?,updated_at=?,resolved_at=?,resolved_by=?,"
                                     "decision=?,comment=?,version=version+1 WHERE id=? AND owner_id=? AND status='PENDING' AND version=?",
                                     (new_status, now, now, owner_id, decision, comment.strip(), review_id, owner_id, expected_version)).rowcount
                if not changed:
                    raise Conflict("review request was decided concurrently")
                self._append_event_db(db, current["task_id"], "HUMAN_REVIEW_DECIDED", "USER", owner_id,
                                      {"review_id": review_id, "review_type": current["review_type"],
                                       "decision": decision, "comment_sha256": hashlib.sha256(comment.encode()).hexdigest(),
                                       "snapshot_sha256": current["snapshot_sha256"]})
                # Rejecting an execution-plan approval atomically blocks that exact
                # run. The task cannot remain paused forever after a terminal decision.
                if current["review_type"] in {"PLAN_APPROVAL", "EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"} and decision == "REJECT":
                    task_row = db.execute("SELECT state,version,data FROM tasks WHERE id=? AND owner_id=?",
                                          (current["task_id"], owner_id)).fetchone()
                    if not task_row:
                        raise KeyError(current["task_id"])
                    task_state, task_version, task_data = task_row
                    task_payload = json.loads(task_data or "{}")
                    active_field = {"PLAN_APPROVAL": "approval_review_id", "EXECUTION_INTERVENTION": "execution_review_id",
                                    "ASSURANCE_INTERVENTION": "assurance_review_id"}[current["review_type"]]
                    expected_state = "WAITING_FOR_APPROVAL" if current["review_type"] == "PLAN_APPROVAL" else "WAITING_FOR_REVIEW"
                    if task_state != expected_state or task_payload.get(active_field) != review_id:
                        raise Conflict("the task is no longer waiting for this review")
                    rejection_key = {"PLAN_APPROVAL": "approval_rejection", "EXECUTION_INTERVENTION": "execution_review_rejection",
                                     "ASSURANCE_INTERVENTION": "assurance_review_rejection"}[current["review_type"]]
                    task_payload.update({"outcome": "BLOCKED", rejection_key: {
                        "review_id": review_id, "comment": comment.strip(), "snapshot_sha256": current["snapshot_sha256"]}})
                    next_version = int(task_version) + 1
                    serialized = json.dumps(task_payload)
                    db.execute("UPDATE tasks SET state='FINALIZED',version=?,data=? WHERE id=? AND owner_id=? AND version=?",
                               (next_version, serialized, current["task_id"], owner_id, task_version))
                    reason = ("blocked: execution plan rejected by reviewer" if current["review_type"] == "PLAN_APPROVAL"
                              else "blocked: assurance checkpoint rejected by reviewer" if current["review_type"] == "ASSURANCE_INTERVENTION"
                              else "blocked: execution checkpoint rejected by reviewer")
                    db.execute("INSERT INTO events(task_id,version,state,reason,data) VALUES(?,?,?,?,?)",
                               (current["task_id"], next_version, "FINALIZED", reason, serialized))
                    self._append_event_db(db, current["task_id"], "TASK_STATE_CHANGED", "SYSTEM", "review_manager",
                                          {"state": "FINALIZED", "reason": reason, "version": next_version, "review_id": review_id})
                updated = db.execute(self._REVIEW_SELECT + " WHERE id=?", (review_id,)).fetchone()
                db.commit()
                return self._review_dict(updated)
            except Exception:
                db.rollback()
                raise

    # --- Safe-boundary execution controls -----------------------------------
    def request_task_pause(self, task_id: str, owner_id: str, reason: str = "User requested a review checkpoint.",
                           title: str = "Execution checkpoint review", instructions: str = "Review the execution checkpoint and approve or reject continuation.") -> dict:
        """Request a pause at the next safe DAG boundary; never interrupt an active node mid-call."""
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                task = db.execute("SELECT state FROM tasks WHERE id=? AND owner_id=?", (task_id, owner_id)).fetchone()
                if not task:
                    raise KeyError(task_id)
                if task[0] not in {"RUNNING", "ASSEMBLED", "ASSURING", "REPAIR_PENDING"}:
                    raise Conflict(f"pause can be requested only during execution or assurance (current state: {task[0]})")
                existing = db.execute("SELECT task_id,owner_id,pause_requested,title,instructions,reason,requested_at,updated_at,version FROM task_controls WHERE task_id=? AND owner_id=?",
                                      (task_id, owner_id)).fetchone()
                if existing and int(existing[2]) == 1:
                    db.commit()
                    return self._task_control_dict(existing)
                if existing:
                    db.execute("UPDATE task_controls SET pause_requested=1,title=?,instructions=?,reason=?,requested_at=?,updated_at=?,version=version+1 WHERE task_id=? AND owner_id=?",
                               (title[:200], instructions[:4000], reason[:1000], now, now, task_id, owner_id))
                else:
                    db.execute("INSERT INTO task_controls(task_id,owner_id,pause_requested,title,instructions,reason,requested_at,updated_at,version) VALUES(?,?,1,?,?,?,?,?,1)",
                               (task_id, owner_id, title[:200], instructions[:4000], reason[:1000], now, now))
                phase = "ASSURANCE" if task[0] in {"ASSEMBLED", "ASSURING", "REPAIR_PENDING"} else "EXECUTION"
                boundary = "NEXT_SAFE_ASSURANCE_BOUNDARY" if phase == "ASSURANCE" else "NEXT_SAFE_DAG_BOUNDARY"
                self._append_event_db(db, task_id, "EXECUTION_PAUSE_REQUESTED", "USER", owner_id,
                                      {"reason": reason[:1000], "title": title[:200], "phase": phase, "resume_boundary": boundary})
                row = db.execute("SELECT task_id,owner_id,pause_requested,title,instructions,reason,requested_at,updated_at,version FROM task_controls WHERE task_id=? AND owner_id=?",
                                 (task_id, owner_id)).fetchone()
                db.commit()
                return self._task_control_dict(row)
            except Exception:
                db.rollback()
                raise

    @staticmethod
    def _task_control_dict(row) -> dict:
        if not row:
            return {}
        keys = ["task_id", "owner_id", "pause_requested", "title", "instructions", "reason", "requested_at", "updated_at", "version"]
        item = dict(zip(keys, row))
        item["pause_requested"] = bool(item["pause_requested"])
        return item

    def task_control(self, task_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT task_id,owner_id,pause_requested,title,instructions,reason,requested_at,updated_at,version FROM task_controls WHERE task_id=? AND owner_id=?",
                             (task_id, owner_id)).fetchone()
        if not row:
            return {"task_id": task_id, "owner_id": owner_id, "pause_requested": False, "version": 0}
        return self._task_control_dict(row)

    def clear_task_pause(self, task_id: str, owner_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("UPDATE task_controls SET pause_requested=0,updated_at=?,version=version+1 WHERE task_id=? AND owner_id=? AND pause_requested=1",
                       (now, task_id, owner_id))

    # --- Explicit project document library --------------------------------
    def add_project_source(self, source_id: str, owner_id: str, project_ref: str, kind: str,
                           ref: str, sha256: str, text: str, trust: str, status: str,
                           flags: list[str] | None = None, metadata: dict | None = None) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref or ""):
            raise ValueError("project_ref must contain only letters, numbers, dot, underscore, colon or hyphen")
        if kind not in {"project_file", "project_pdf_page"}:
            raise ValueError("unsupported project source kind")
        if status not in {"OK", "TRUNCATED", "OCR_REQUIRED", "OCR_COMPLETED", "OCR_FAILED", "EXTRACTION_FAILED", "NOT_EXTRACTED_LIMIT", "QUARANTINED"}:
            raise ValueError("unsupported project source extraction status")
        if (not text.strip() and status not in {"OCR_REQUIRED", "OCR_FAILED", "EXTRACTION_FAILED", "NOT_EXTRACTED_LIMIT", "QUARANTINED"}) or len(text) > 200_000:
            raise ValueError("project source text must contain 1-200,000 characters unless the extraction status is explicitly unreadable")
        expected = hashlib.sha256(text[:200_000].encode()).hexdigest()
        if sha256 != expected:
            raise ValueError("project source SHA-256 does not match its content")
        now = datetime.now(timezone.utc).isoformat()
        metadata = dict(metadata or {})
        actor_id = owner_id
        with closing(self._connect()) as db:
            memberships = db.execute("SELECT project_owner_id,role FROM project_memberships WHERE user_id=? AND project_ref=? AND status='ACTIVE' ORDER BY created_at",
                                      (actor_id, project_ref)).fetchall()
        if len(memberships) > 1:
            raise Conflict("project reference is ambiguous across workspaces; use a unique reference")
        if memberships:
            membership = memberships[0]
            if membership[1] != "EDITOR":
                raise PermissionError("project viewer access is read-only")
            owner_id = str(membership[0])
        else:
            # The owner-scoped project library can be used before the first task
            # exists. Ensure its tenant row exists so the later authorization
            # joins do not silently hide a valid owner-created source.
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                self._ensure_tenant(db, owner_id)
                db.commit()
        tenant_id = f"tenant:{owner_id}"
        object_record = self._store_large_payload(tenant_id, owner_id, "project-source",
            text.encode("utf-8"), "text/plain; charset=utf-8", {"project_ref": project_ref, "source_id": source_id})
        if object_record:
            metadata["object_storage"] = {"key": object_record.key, "sha256": object_record.sha256,
                "size_bytes": object_record.size_bytes, "object_id": object_record.object_id}
        stored_text = "" if object_record else text[:200_000]
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute("SELECT id,owner_id,project_ref,kind,ref,sha256,text,trust,status,flags,metadata_json,created_at,storage_ref"
                                      " FROM project_sources WHERE owner_id=? AND project_ref=? AND sha256=?",
                                      (owner_id, project_ref, sha256)).fetchone()
                if not existing:
                    count, used_bytes = db.execute("SELECT COUNT(*),COALESCE(SUM(length(CAST(text AS BLOB))),0) FROM project_sources WHERE owner_id=? AND project_ref=?",
                                                    (owner_id, project_ref)).fetchone()
                    object_bytes = db.execute("SELECT COALESCE(SUM(size_bytes),0) FROM object_records WHERE owner_id=? AND kind='project-source' AND status='ACTIVE'",
                                              (owner_id,)).fetchone()[0]
                    if int(count) >= MAX_PROJECT_SOURCE_COUNT:
                        raise StorageLimitExceeded(f"project source limit of {MAX_PROJECT_SOURCE_COUNT} records reached")
                    if int(used_bytes) + int(object_bytes) + len(text.encode("utf-8")) > MAX_PROJECT_SOURCE_BYTES:
                        raise StorageLimitExceeded("project source storage limit of 100 MiB reached")
                    db.execute("INSERT INTO project_sources(id,owner_id,project_ref,kind,ref,sha256,text,trust,status,flags,metadata_json,created_at,storage_ref,tenant_id)"
                               " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (source_id, owner_id, project_ref, kind, ref[:240], sha256, stored_text, trust, status,
                                json.dumps(flags or []), json.dumps(metadata, sort_keys=True), now,
                                object_record.key if object_record else None, tenant_id))
                    if object_record:
                        self._persist_object_record(db, object_record)
                    self._consume_usage_db(db, tenant_id, owner_id, "storage_bytes", bytes_used=len(text.encode("utf-8")))
                    self._record_security_event_db(db, tenant_id, actor_id, "PROJECT_SOURCE_ADDED", "project", project_ref,
                                                   {"source_id_sha256": hashlib.sha256(source_id.encode()).hexdigest(),
                                                    "content_sha256": sha256, "role": "OWNER" if actor_id == owner_id else "EDITOR"})
                row = db.execute("SELECT id,owner_id,project_ref,kind,ref,sha256,text,trust,status,flags,metadata_json,created_at,storage_ref"
                                 " FROM project_sources WHERE owner_id=? AND project_ref=? AND sha256=?",
                                 (owner_id, project_ref, sha256)).fetchone()
                db.commit()
            except Exception:
                db.rollback(); raise
        item = self._project_source_dict(row)
        if item.get("storage_ref"):
            item["text"] = self._load_object_payload(item["storage_ref"], tenant_id, owner_id).decode("utf-8")
        item.pop("storage_ref", None)
        return item

    @staticmethod
    def _project_source_dict(row) -> dict:
        if not row:
            raise KeyError("project source")
        keys = ["id", "owner_id", "project_ref", "kind", "ref", "sha256", "text", "trust_class",
                "extraction_status", "flags", "metadata", "created_at", "storage_ref"]
        item = dict(zip(keys, row))
        item["flags"] = json.loads(item["flags"] or "[]")
        item["metadata"] = json.loads(item["metadata"] or "{}")
        # Storage keys are internal locators and never become API-visible metadata.
        item["metadata"].pop("object_storage", None)
        return item

    def list_project_libraries(self, user_id: str) -> list[dict]:
        """List project libraries the user can access without exposing source text.

        A project is discoverable only through an active owner tenant or an
        active project + workspace membership. The list is a convenience index;
        every subsequent source retrieval is still checked by project_sources.
        """
        query = """SELECT ps.project_ref, COUNT(*) AS source_count,
                          SUM(CASE WHEN ps.status IN ('OK','TRUNCATED','OCR_COMPLETED') THEN 1 ELSE 0 END) AS usable_source_count,
                          MAX(ps.created_at) AS updated_at
                   FROM project_sources ps
                   JOIN tenants t ON t.id=ps.tenant_id AND t.status='ACTIVE'
                   WHERE ps.owner_id=? OR EXISTS (
                       SELECT 1 FROM project_memberships pm
                       JOIN tenant_memberships tm ON tm.tenant_id=pm.tenant_id
                           AND tm.user_id=pm.user_id AND tm.status='ACTIVE'
                       WHERE pm.tenant_id=ps.tenant_id AND pm.project_owner_id=ps.owner_id
                         AND pm.project_ref=ps.project_ref AND pm.user_id=? AND pm.status='ACTIVE'
                   )
                   GROUP BY ps.project_ref ORDER BY ps.project_ref"""
        with closing(self._connect()) as db:
            rows = db.execute(query, (user_id, user_id)).fetchall()
        return [{"project_ref": str(row[0]), "source_count": int(row[1]),
                 "usable_source_count": int(row[2] or 0), "updated_at": row[3]}
                for row in rows]

    def project_sources(self, owner_id: str, project_ref: str, include_text: bool = False) -> list[dict]:
        cols = "ps.id,ps.owner_id,ps.project_ref,ps.kind,ps.ref,ps.sha256," + ("ps.text" if include_text else "''") + ",ps.trust,ps.status,ps.flags,ps.metadata_json,ps.created_at,ps.storage_ref"
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT {cols} FROM project_sources ps JOIN tenants t ON t.id=ps.tenant_id AND t.status='ACTIVE' WHERE ps.project_ref=? AND (ps.owner_id=? OR EXISTS (SELECT 1 FROM project_memberships pm JOIN tenant_memberships tm ON tm.tenant_id=pm.tenant_id AND tm.user_id=pm.user_id AND tm.status='ACTIVE' WHERE pm.tenant_id=ps.tenant_id AND pm.project_owner_id=ps.owner_id AND pm.project_ref=ps.project_ref AND pm.user_id=? AND pm.status='ACTIVE')) ORDER BY ps.created_at DESC,ps.id",
                              (project_ref, owner_id, owner_id)).fetchall()
        items = []
        for row in rows:
            item = self._project_source_dict(row)
            if include_text and item.get("storage_ref") and item.get("extraction_status") != "REVOKED":
                item["text"] = self._load_object_payload(item["storage_ref"], f"tenant:{item['owner_id']}", item["owner_id"]).decode("utf-8")
            item.pop("storage_ref", None)
            items.append(item)
        return items

    def project_source(self, source_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT ps.id,ps.owner_id,ps.project_ref,ps.kind,ps.ref,ps.sha256,ps.text,ps.trust,ps.status,ps.flags,ps.metadata_json,ps.created_at,ps.storage_ref"
                             " FROM project_sources ps JOIN tenants t ON t.id=ps.tenant_id AND t.status='ACTIVE' WHERE ps.id=? AND (ps.owner_id=? OR EXISTS (SELECT 1 FROM project_memberships pm JOIN tenant_memberships tm ON tm.tenant_id=pm.tenant_id AND tm.user_id=pm.user_id AND tm.status='ACTIVE' WHERE pm.tenant_id=ps.tenant_id AND pm.project_owner_id=ps.owner_id AND pm.project_ref=ps.project_ref AND pm.user_id=? AND pm.status='ACTIVE'))", (source_id, owner_id, owner_id)).fetchone()
        if not row:
            raise KeyError(source_id)
        item = self._project_source_dict(row)
        if item.get("storage_ref") and item.get("extraction_status") != "REVOKED":
            item["text"] = self._load_object_payload(item["storage_ref"], f"tenant:{item['owner_id']}", item["owner_id"]).decode("utf-8")
        item.pop("storage_ref", None)
        return item

    def revoke_project_source(self, source_id: str, owner_id: str, reason: str = "") -> dict:
        """Redact a project source and all task-local copies derived from it.

        Direct project-library snapshots and their recursively copied task-history
        descendants are tombstoned in one transaction. Previously generated task
        artifacts remain historical records and receive source-revocation alerts.
        """
        now = datetime.now(timezone.utc).isoformat()
        reason_digest = hashlib.sha256((reason or "").encode("utf-8")).hexdigest()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                root = db.execute("SELECT id,owner_id,project_ref,sha256,status,flags,metadata_json,storage_ref,tenant_id "
                                  "FROM project_sources WHERE id=? AND owner_id=?", (source_id, owner_id)).fetchone()
                if not root:
                    raise KeyError(source_id)
                root_id, root_owner, project_ref, root_sha, root_status, root_flags, root_meta, root_storage_ref, root_tenant_id = root
                objects_to_delete: list[tuple[str, str, str]] = []
                existing = db.execute("SELECT revoked_at,derived_copy_count,reason_sha256 FROM project_source_revocations "
                                      "WHERE owner_id=? AND project_ref=? AND project_source_id=?",
                                      (owner_id, project_ref, source_id)).fetchone()
                if existing:
                    db.commit()
                    return {"revoked": True, "already_revoked": True, "source_id": source_id,
                            "project_ref": project_ref, "source_sha256": root_sha,
                            "revoked_at": existing[0], "derived_copy_count": int(existing[1]),
                            "reason_sha256": existing[2], "affected_tasks": []}

                rows = db.execute("SELECT s.id,s.task_id,s.kind,s.sha256,s.status,s.flags,s.metadata_json,s.storage_ref "
                                  "FROM sources s").fetchall()
                by_id = {(str(row[1]), int(row[0])): row for row in rows}
                direct: list[tuple[str, int, str]] = []
                for row in rows:
                    row_id, task_id, kind, row_sha, row_status, row_flags, meta_raw, row_storage_ref = row
                    if kind != "project_library":
                        continue
                    try:
                        meta = json.loads(meta_raw or "{}")
                    except (TypeError, json.JSONDecodeError):
                        continue
                    provenance = meta.get("source_provenance") or {}
                    if (provenance.get("source_library") == "PROJECT"
                            and provenance.get("project_ref") == project_ref
                            and str(provenance.get("project_source_id")) == str(source_id)):
                        direct.append((str(task_id), int(row_id), str(row_sha)))

                queue = [(task_id, sid, sha) for task_id, sid, sha in direct]
                visited: set[tuple[str, int]] = set()
                descendants: list[dict] = []
                while queue:
                    origin_task, origin_id, origin_sha = queue.pop(0)
                    origin_key = (origin_task, origin_id)
                    if origin_key in visited:
                        continue
                    visited.add(origin_key)
                    for row in rows:
                        row_id, target_task, kind, row_sha, row_status, row_flags, meta_raw, row_storage_ref = row
                        if kind != "task_history_snapshot":
                            continue
                        target_key = (str(target_task), int(row_id))
                        if target_key in visited:
                            continue
                        try:
                            meta = json.loads(meta_raw or "{}")
                            provenance = meta.get("source_provenance") or {}
                            edge_task = str(provenance.get("source_task_id") or "")
                            edge_id = int(provenance.get("source_task_source_id"))
                        except (TypeError, ValueError, json.JSONDecodeError):
                            continue
                        if edge_task == origin_task and edge_id == origin_id:
                            descendants.append({"task_id": str(target_task), "source_id": int(row_id),
                                                "source_sha256": str(row_sha), "origin_task_id": origin_task,
                                                "origin_source_id": origin_id})
                            queue.append((str(target_task), int(row_id), str(row_sha)))

                redactions = [{"task_id": task_id, "source_id": sid, "source_sha256": sha,
                               "direct_project_copy": True} for task_id, sid, sha in direct]
                redactions += [{**item, "direct_project_copy": False} for item in descendants]
                for item in redactions:
                    row = by_id.get((item["task_id"], item["source_id"]))
                    if not row:
                        continue
                    _, target_task, _, _, _, flags_raw, meta_raw, row_storage_ref = row
                    try:
                        meta = json.loads(meta_raw or "{}")
                    except (TypeError, json.JSONDecodeError):
                        meta = {}
                    flags = json.loads(flags_raw or "[]")
                    if "source_revoked" not in flags:
                        flags.append("source_revoked")
                    if row_storage_ref:
                        holder, tenant_ref = self._task_holder_db(db, target_task)
                        objects_to_delete.append((str(row_storage_ref), tenant_ref, holder))
                        db.execute("UPDATE object_records SET status='DELETION_PENDING' WHERE storage_key=? AND owner_id=?", (row_storage_ref, holder))
                    meta["source_revocation"] = {
                        "revoked_at": now, "original_sha256": item["source_sha256"],
                        "root_source_library": "PROJECT", "root_project_ref": project_ref,
                        "root_project_source_id": source_id, "reason_sha256": reason_digest,
                    }
                    db.execute("UPDATE sources SET text='',status='REVOKED',flags=?,metadata_json=? WHERE id=? AND task_id=?",
                               (json.dumps(flags), json.dumps(meta, sort_keys=True), item["source_id"], target_task))
                    db.execute("DELETE FROM source_embeddings WHERE source_key IN (?,?)",
                               (f"TASK:{target_task}:{item['source_id']}", f"HISTORY:{target_task}:{item['source_id']}"))
                    event = "PROJECT_SOURCE_COPY_REVOKED" if item["direct_project_copy"] else "HISTORICAL_SOURCE_COPY_REVOKED"
                    self._append_event_db(db, str(target_task), event, "SYSTEM", "source_revocation",
                        {"project_ref": project_ref, "project_source_id": source_id,
                         "project_source_sha256": root_sha, "target_source_id": item["source_id"],
                         "target_source_sha256": item["source_sha256"], "reason_sha256": reason_digest})
                try:
                    root_meta_dict = json.loads(root_meta or "{}")
                except (TypeError, json.JSONDecodeError):
                    root_meta_dict = {}
                root_flags_list = json.loads(root_flags or "[]")
                if "source_revoked" not in root_flags_list:
                    root_flags_list.append("source_revoked")
                root_meta_dict["source_revocation"] = {"revoked_at": now, "original_sha256": root_sha,
                    "root_project_ref": project_ref, "root_project_source_id": source_id,
                    "reason_sha256": reason_digest}
                if root_storage_ref:
                    objects_to_delete.append((str(root_storage_ref), str(root_tenant_id or ("tenant:" + owner_id)), owner_id))
                    db.execute("UPDATE object_records SET status='DELETION_PENDING' WHERE storage_key=? AND owner_id=?", (root_storage_ref, owner_id))
                db.execute("UPDATE project_sources SET text='',status='REVOKED',flags=?,metadata_json=? WHERE id=? AND owner_id=?",
                           (json.dumps(root_flags_list), json.dumps(root_meta_dict, sort_keys=True), source_id, owner_id))
                db.execute("DELETE FROM source_embeddings WHERE source_key=?", (f"PROJECT:{source_id}",))
                db.execute("INSERT INTO project_source_revocations(owner_id,project_ref,project_source_id,source_sha256,reason_sha256,revoked_at,derived_copy_count) VALUES(?,?,?,?,?,?,?)",
                           (owner_id, project_ref, source_id, root_sha, reason_digest, now, len(redactions)))
                db.commit()
                if self.object_store:
                    for object_key, tenant_ref, object_owner in set(objects_to_delete):
                        try:
                            self.object_store.delete(object_key, tenant_ref, object_owner)
                            with closing(self._connect()) as cleanup_db, cleanup_db:
                                cleanup_db.execute("UPDATE object_records SET status='DELETED' WHERE storage_key=? AND owner_id=?", (object_key, object_owner))
                        except Exception:
                            pass  # tombstone blocks access; retention sweep can retry physical cleanup.
                return {"revoked": True, "already_revoked": False, "source_id": source_id,
                        "project_ref": project_ref, "source_sha256": root_sha, "revoked_at": now,
                        "derived_copy_count": len(redactions), "reason_sha256": reason_digest,
                        "affected_tasks": sorted({x["task_id"] for x in redactions})}
            except Exception:
                db.rollback()
                raise

    def delete_project_source(self, source_id: str, owner_id: str) -> bool:
        """Compatibility wrapper; deletion now performs recursive redaction."""
        try:
            self.revoke_project_source(source_id, owner_id, "Legacy delete_project_source API")
            return True
        except KeyError:
            return False

    def put_source_embedding(self, source_key: str, source_sha256: str, provider: str,
                             vector: list[float]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO source_embeddings(source_key,source_sha256,provider,dimensions,vector_json,embedded_at)"
                       " VALUES(?,?,?,?,?,?)", (source_key, source_sha256, provider, len(vector), json.dumps(vector), now))

    def get_source_embedding(self, source_key: str, source_sha256: str, provider: str) -> list[float] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT dimensions,vector_json,source_sha256 FROM source_embeddings WHERE source_key=? AND provider=?",
                             (source_key, provider)).fetchone()
        if not row or row[2] != source_sha256:
            return None
        vector = json.loads(row[1])
        return vector if isinstance(vector, list) and len(vector) == row[0] else None

    def _append_event_db(self, db, task_id: str, event_type: str, actor_type: str, actor_id: str, payload: dict) -> dict:
        if self.backend == "postgresql":
            # Serialize event-chain extension per task without globally serializing tenants.
            db.execute("SELECT id FROM tasks WHERE id=? FOR UPDATE", (task_id,)).fetchone()
        now = datetime.now(timezone.utc).isoformat()
        row = db.execute("SELECT sequence,event_hash FROM audit_events WHERE task_id=? ORDER BY sequence DESC LIMIT 1",
                         (task_id,)).fetchone()
        sequence = (row[0] + 1) if row else 1
        previous = row[1] if row else "GENESIS"
        safe_payload = redact_mapping(payload)
        payload_json = json.dumps(safe_payload, sort_keys=True, separators=(",", ":"), default=str)
        material = json.dumps({"task_id": task_id, "sequence": sequence, "event_type": event_type,
                               "actor_type": actor_type, "actor_id": actor_id, "payload": safe_payload,
                               "previous_hash": previous, "at": now}, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(material.encode()).hexdigest()
        event = TaskEvent(task_id=task_id, sequence=sequence, event_type=event_type,
                          actor_type=actor_type, actor_id=actor_id, payload=safe_payload,
                          previous_hash=previous, event_hash=digest, at=now)
        db.execute("INSERT INTO audit_events(task_id,sequence,event_type,actor_type,actor_id,payload,previous_hash,event_hash,at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (task_id, sequence, event_type, actor_type, actor_id, payload_json, previous, digest, now))
        return {"task_id": task_id, "sequence": sequence, "event_type": event_type, "event_hash": event.event_hash, "at": now}

    def append_event(self, task_id: str, event_type: str, actor_type: str, actor_id: str, payload: dict) -> dict:
        """Append a serialized hash-chained event. BEGIN IMMEDIATE prevents concurrent sequence races."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                result = self._append_event_db(db, task_id, event_type, actor_type, actor_id, payload)
                db.commit()
                return result
            except Exception:
                db.rollback()
                raise

    def audit_events(self, task_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT sequence,event_type,actor_type,actor_id,payload,previous_hash,event_hash,at FROM audit_events WHERE task_id=? ORDER BY sequence",
                              (task_id,)).fetchall()
        result = []
        for r in rows:
            event = TaskEvent(task_id=task_id, sequence=r[0], event_type=r[1], actor_type=r[2],
                              actor_id=r[3], payload=json.loads(r[4]), previous_hash=r[5],
                              event_hash=r[6], at=r[7])
            result.append(event.model_dump(mode="json", exclude={"schema_version"}))
        return result

    def verify_event_chain(self, task_id: str) -> dict:
        """Verify sequence continuity, predecessor links, and canonical event hashes."""
        events = self.audit_events(task_id)
        previous = "GENESIS"
        issues: list[str] = []
        erased = 0
        with closing(self._connect()) as db:
            task_exists = db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is not None
        for expected_sequence, event in enumerate(events, start=1):
            if event["sequence"] != expected_sequence:
                issues.append(f"sequence gap at {expected_sequence}")
            if event["previous_hash"] != previous:
                issues.append(f"predecessor hash mismatch at sequence {event['sequence']}")
            if not task_exists and set(event["payload"]) == {"erased"}:
                erased += 1  # links are still checked; the content no longer exists
                previous = event["event_hash"]
                continue
            material = json.dumps({"task_id": task_id, "sequence": event["sequence"],
                "event_type": event["event_type"], "actor_type": event["actor_type"],
                "actor_id": event["actor_id"], "payload": event["payload"],
                "previous_hash": event["previous_hash"], "at": event["at"]},
                sort_keys=True, separators=(",", ":"), default=str)
            digest = hashlib.sha256(material.encode()).hexdigest()
            if digest != event["event_hash"]:
                issues.append(f"event hash mismatch at sequence {event['sequence']}")
            previous = event["event_hash"]
        return {"status": "PASS" if not issues else "FAIL", "task_id": task_id,
                "events_checked": len(events), "events_erased": erased, "head_hash": previous, "issues": issues}

    def add_memory(self, memory_id: str, owner_id: str, scope: str, label: str, content: str,
                   tags: list[str] | None = None, source_task_id: str | None = None,
                   expires_at: str | None = None, scope_ref: str | None = None,
                   provenance: dict | None = None, freshness_ttl_days: int | None = None) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        provenance = provenance or {}
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        tenant_id = f"tenant:{owner_id}"
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_tenant(db, owner_id)
                record = MemoryRecord(id=memory_id, owner_id=owner_id, tenant_id=tenant_id,
                    scope=scope, label=label, content=content, tags=tags or [], status="ACTIVE",
                    provenance=provenance, content_sha256=content_hash, created_at=now,
                    updated_at=now, last_verified_at=now, expires_at=expires_at, scope_ref=scope_ref,
                    freshness_ttl_days=freshness_ttl_days)
                db.execute("INSERT INTO memories(id,owner_id,scope,label,content,tags,status,source_task_id,created_at,updated_at,last_verified_at,expires_at,version,scope_ref,provenance_json,freshness_ttl_days,tenant_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
                           (memory_id, owner_id, scope, label, content, json.dumps(tags or []), "ACTIVE", source_task_id, now, now, now, expires_at, scope_ref,
                            json.dumps(provenance, sort_keys=True), freshness_ttl_days, tenant_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get_memory(memory_id, owner_id)

    def get_memory(self, memory_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,owner_id,scope,label,content,tags,status,source_task_id,created_at,updated_at,last_verified_at,expires_at,version,scope_ref,provenance_json,freshness_ttl_days,tenant_id FROM memories WHERE id=? AND owner_id=?",
                             (memory_id, owner_id)).fetchone()
        if not row:
            raise KeyError(memory_id)
        keys = ["id", "owner_id", "scope", "label", "content", "tags", "status", "source_task_id", "created_at", "updated_at", "last_verified_at", "expires_at", "version", "scope_ref", "provenance", "freshness_ttl_days", "tenant_id"]
        item = dict(zip(keys, row)); item["tags"] = json.loads(item["tags"]); item["provenance"] = json.loads(item["provenance"] or "{}")
        item["content_sha256"] = hashlib.sha256(item["content"].encode("utf-8")).hexdigest()
        return MemoryRecord.model_validate(item).model_dump(mode="json")

    def get_memory_record(self, memory_id: str, owner_id: str) -> MemoryRecord:
        return MemoryRecord.model_validate(self.get_memory(memory_id, owner_id))

    def memories(self, owner_id: str, scope: str | None = None, status: str | None = "ACTIVE",
                 scope_ref: str | None = None) -> list[dict]:
        sql = "SELECT id FROM memories WHERE owner_id=?"; args: list = [owner_id]
        if scope:
            sql += " AND scope=?"; args.append(scope)
        if status:
            sql += " AND status=?"; args.append(status)
        if scope_ref is not None:
            sql += " AND scope_ref=?"; args.append(scope_ref)
        sql += " ORDER BY updated_at DESC"
        with closing(self._connect()) as db:
            ids = [r[0] for r in db.execute(sql, args)]
        return [self.get_memory(i, owner_id) for i in ids]

    def put_memory_embedding(self, memory_id: str, memory_version: int, provider: str,
                             vector: list[float], content_sha256: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            # Only the current version vector is eligible for retrieval. Remove
            # obsolete versions/provider vectors so edits and provider changes
            # do not leave stale derived representations in the active index.
            db.execute("DELETE FROM memory_embeddings WHERE memory_id=? AND (memory_version!=? OR provider!=?)",
                       (memory_id, memory_version, provider))
            db.execute("INSERT OR REPLACE INTO memory_embeddings(memory_id,memory_version,provider,dimensions,vector_json,content_sha256,embedded_at) VALUES(?,?,?,?,?,?,?)",
                       (memory_id, memory_version, provider, len(vector), json.dumps(vector), content_sha256, now))

    def get_memory_embedding(self, memory_id: str, memory_version: int, provider: str,
                             content_sha256: str) -> list[float] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT dimensions,vector_json,content_sha256 FROM memory_embeddings WHERE memory_id=? AND memory_version=? AND provider=?",
                             (memory_id, memory_version, provider)).fetchone()
        if not row or row[2] != content_sha256:
            return None
        vector = json.loads(row[1])
        return vector if len(vector) == row[0] else None

    def add_memory_conflict(self, conflict_id: str, owner_id: str, new_memory: dict,
                            existing_memory: dict, relation: str, status: str,
                            similarity: float | None, rationale: str = "", model_identity: str | None = None) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        new_snapshot = {k: new_memory[k] for k in ("id", "version", "label", "content", "content_sha256", "scope", "scope_ref")}
        old_snapshot = {k: existing_memory[k] for k in ("id", "version", "label", "content", "content_sha256", "scope", "scope_ref")}
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO memory_conflicts(id,owner_id,new_memory_id,existing_memory_id,new_memory_version,existing_memory_version,new_snapshot_json,existing_snapshot_json,relation,status,similarity,rationale,model_identity,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (conflict_id, owner_id, new_memory["id"], existing_memory["id"], new_memory["version"], existing_memory["version"],
                        json.dumps(new_snapshot, sort_keys=True), json.dumps(old_snapshot, sort_keys=True), relation, status, similarity, rationale, model_identity, now))
        with closing(self._connect()) as db:
            row = db.execute("SELECT id FROM memory_conflicts WHERE owner_id=? AND new_memory_id=? AND existing_memory_id=? AND new_memory_version=? AND existing_memory_version=?",
                             (owner_id, new_memory["id"], existing_memory["id"], new_memory["version"], existing_memory["version"])).fetchone()
        return self.get_memory_conflict(row[0], owner_id)

    def get_memory_conflict(self, conflict_id: str, owner_id: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute("SELECT id,owner_id,new_memory_id,existing_memory_id,new_memory_version,existing_memory_version,new_snapshot_json,existing_snapshot_json,relation,status,similarity,rationale,model_identity,created_at,resolved_at FROM memory_conflicts WHERE id=? AND owner_id=?",
                             (conflict_id, owner_id)).fetchone()
        if not row:
            raise KeyError(conflict_id)
        keys = ["id", "owner_id", "new_memory_id", "existing_memory_id", "new_memory_version", "existing_memory_version", "new_memory", "existing_memory", "relation", "status", "similarity", "rationale", "model_identity", "created_at", "resolved_at"]
        item = dict(zip(keys, row))
        item["new_memory"] = json.loads(item["new_memory"])
        item["existing_memory"] = json.loads(item["existing_memory"])
        return item

    def memory_conflicts(self, owner_id: str, include_resolved: bool = False) -> list[dict]:
        with closing(self._connect()) as db:
            if include_resolved:
                rows = db.execute("SELECT id FROM memory_conflicts WHERE owner_id=? ORDER BY created_at DESC", (owner_id,)).fetchall()
            else:
                rows = db.execute("SELECT id FROM memory_conflicts WHERE owner_id=? AND status IN ('POTENTIAL','CONFIRMED_CONFLICT') ORDER BY created_at DESC", (owner_id,)).fetchall()
        return [self.get_memory_conflict(row[0], owner_id) for row in rows]

    def resolve_memory_conflict(self, conflict_id: str, owner_id: str, resolution: str) -> dict:
        """Apply the user's memory-conflict decision atomically and version-safely."""
        mapping = {"KEEP_NEW": ("RESOLVED_KEEP_NEW", "existing"),
                   "KEEP_EXISTING": ("RESOLVED_KEEP_EXISTING", "new"),
                   "KEEP_BOTH": ("RESOLVED_KEEP_BOTH", None),
                   "MARK_BOTH_STALE": ("RESOLVED_BOTH_STALE", "both"),
                   "DISMISS": ("DISMISSED", None)}
        if resolution not in mapping:
            raise ValueError("resolution must be KEEP_NEW, KEEP_EXISTING, KEEP_BOTH, MARK_BOTH_STALE or DISMISS")
        status, action = mapping[resolution]
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT new_memory_id,existing_memory_id,new_memory_version,existing_memory_version,status FROM memory_conflicts WHERE id=? AND owner_id=?",
                                 (conflict_id, owner_id)).fetchone()
                if not row:
                    raise KeyError(conflict_id)
                new_id, old_id, new_version, old_version, current_status = row
                if current_status not in ("POTENTIAL", "CONFIRMED_CONFLICT"):
                    raise Conflict("memory conflict has already been resolved")
                current_new = db.execute("SELECT version FROM memories WHERE id=? AND owner_id=?", (new_id, owner_id)).fetchone()
                current_old = db.execute("SELECT version FROM memories WHERE id=? AND owner_id=?", (old_id, owner_id)).fetchone()
                if not current_new or not current_old:
                    raise KeyError(conflict_id)
                if current_new[0] != new_version or current_old[0] != old_version:
                    raise Conflict("memory changed after this conflict was assessed; review the newest conflict record")
                status_targets = []
                if action in ("existing", "both"):
                    status_targets.append((old_id, "SUPERSEDED" if action == "existing" else "STALE"))
                if action in ("new", "both"):
                    status_targets.append((new_id, "SUPERSEDED" if action == "new" else "STALE"))
                for memory_id, memory_status in status_targets:
                    changed = db.execute("UPDATE memories SET status=?,updated_at=?,version=version+1 WHERE id=? AND owner_id=?",
                                         (memory_status, now, memory_id, owner_id)).rowcount
                    if not changed:
                        raise KeyError(memory_id)
                    # Any other open comparison referencing the previous memory
                    # version is no longer actionable; invalidate it atomically.
                    db.execute("UPDATE memory_conflicts SET status='INVALIDATED_MEMORY_CHANGED',resolved_at=? "
                               "WHERE owner_id=? AND status IN ('POTENTIAL','CONFIRMED_CONFLICT') "
                               "AND ((new_memory_id=? AND new_memory_version<?) OR (existing_memory_id=? AND existing_memory_version<?))",
                               (now, owner_id, memory_id, new_version if memory_id == new_id else old_version,
                                memory_id, new_version if memory_id == new_id else old_version))
                    # Inactive memories are excluded from retrieval; remove their
                    # derived vectors in the same transaction to avoid retaining
                    # searchable representations of stale/superseded content.
                    if memory_status != "ACTIVE":
                        db.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                db.execute("UPDATE memory_conflicts SET status=?,resolved_at=? WHERE id=? AND owner_id=?",
                           (status, now, conflict_id, owner_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get_memory_conflict(conflict_id, owner_id)

    def update_memory_conflict(self, conflict_id: str, owner_id: str, status: str) -> dict:
        allowed = {"DISMISSED", "RESOLVED_KEEP_BOTH", "RESOLVED_KEEP_NEW", "RESOLVED_KEEP_EXISTING", "RESOLVED_BOTH_STALE"}
        if status not in allowed:
            raise ValueError("unsupported memory conflict resolution")
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db, db:
            changed = db.execute("UPDATE memory_conflicts SET status=?,resolved_at=? WHERE id=? AND owner_id=?",
                                 (status, now, conflict_id, owner_id)).rowcount
            if not changed:
                raise KeyError(conflict_id)
        return self.get_memory_conflict(conflict_id, owner_id)

    def update_memory(self, memory_id: str, owner_id: str, **changes) -> dict:
        current = self.get_memory(memory_id, owner_id)
        allowed = {"label", "content", "tags", "status", "expires_at", "scope_ref", "freshness_ttl_days", "provenance"}
        if set(changes) - allowed:
            raise ValueError("unsupported memory fields")
        current.update(changes)
        now = datetime.now(timezone.utc).isoformat()
        previous_version = int(current["version"])
        current["updated_at"] = now
        current["version"] = previous_version + 1
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed = db.execute("UPDATE memories SET label=?,content=?,tags=?,status=?,updated_at=?,last_verified_at=?,expires_at=?,version=?,scope_ref=?,freshness_ttl_days=?,provenance_json=? WHERE id=? AND owner_id=? AND version=?",
                           (current["label"], current["content"], json.dumps(current["tags"]), current["status"], now,
                            now if current["status"] == "ACTIVE" else current["last_verified_at"], current["expires_at"], current["version"], current["scope_ref"], current.get("freshness_ttl_days"),
                            json.dumps(current.get("provenance", {}), sort_keys=True), memory_id, owner_id, previous_version)).rowcount
                if not changed:
                    raise Conflict("memory changed concurrently; reload before updating")
                # An assessment belongs to exact immutable memory versions. Once
                # either side changes, old open comparisons must not stay pending.
                db.execute("UPDATE memory_conflicts SET status='INVALIDATED_MEMORY_CHANGED',resolved_at=? "
                           "WHERE owner_id=? AND status IN ('POTENTIAL','CONFIRMED_CONFLICT') "
                           "AND ((new_memory_id=? AND new_memory_version=?) OR (existing_memory_id=? AND existing_memory_version=?))",
                           (now, owner_id, memory_id, previous_version, memory_id, previous_version))
                # Every memory version change invalidates its previous vector,
                # even if no embedding provider is configured for this process.
                # The next semantic search will re-embed the current version.
                db.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                db.commit()
            except Exception:
                db.rollback()
                raise
        return self.get_memory(memory_id, owner_id)

    def delete_memory(self, memory_id: str, owner_id: str) -> None:
        """Delete memory and its derived searchable vectors/conflict projections."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                exists = db.execute("SELECT 1 FROM memories WHERE id=? AND owner_id=?", (memory_id, owner_id)).fetchone()
                if not exists:
                    raise KeyError(memory_id)
                db.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
                db.execute("DELETE FROM memory_conflicts WHERE owner_id=? AND (new_memory_id=? OR existing_memory_id=?)",
                           (owner_id, memory_id, memory_id))
                db.execute("DELETE FROM memories WHERE id=? AND owner_id=?", (memory_id, owner_id))
                db.commit()
            except Exception:
                db.rollback()
                raise
