from __future__ import annotations
import json, logging, sqlite3
from pathlib import Path
import pytest

from probatum.kernel.task_budget import TaskBudget, TaskBudgetExceeded
from probatum.kernel.provider_health import ProviderHealthRegistry, CircuitOpen
from probatum.observability.alerts import AlertManager
from probatum.observability.tracing import span
from probatum.ops.backup import backup_database, backup_local_objects
from probatum.ops.restore import restore_database, restore_local_objects


def test_task_budget_rejects_overrun_without_mutating_usage():
    budget = TaskBudget("task-safe", {"model_calls": 1})
    budget.consume("model_calls")
    with pytest.raises(TaskBudgetExceeded):
        budget.consume("model_calls")
    assert budget.used["model_calls"] == 1


def test_task_budget_max_parallelism_is_peak_not_cumulative():
    budget = TaskBudget("task-safe", {"parallelism": 2})
    budget.observe_max("parallelism", 2)
    budget.observe_max("parallelism", 1)
    assert budget.used["parallelism"] == 2
    with pytest.raises(TaskBudgetExceeded):
        budget.observe_max("parallelism", 3)


def test_provider_circuit_breaker_opens_and_recovers():
    registry = ProviderHealthRegistry(threshold=2, cooldown_seconds=1)
    error = TimeoutError("network")
    registry.record_failure("provider.test", error)
    registry.record_failure("provider.test", error)
    with pytest.raises(CircuitOpen):
        registry.before_call("provider.test")
    import time
    time.sleep(1.05)
    registry.before_call("provider.test")
    registry.record_success("provider.test", 12)
    assert registry.snapshot()["provider.test"]["status"] == "HEALTHY"


def test_alerts_are_bounded_and_deduplicated():
    manager = AlertManager(max_items=2)
    first = manager.emit("stuck_task", fingerprint="jobset", details={"age_seconds": 100, "secret": "never"})
    assert first is not None
    assert manager.emit("stuck_task", fingerprint="jobset") is None
    assert "secret" not in manager.list()[0]["details"]


def test_trace_spans_emit_only_bounded_metadata(caplog):
    with caplog.at_level(logging.INFO, logger="probatum.trace"):
        with span("model.call", task_id="task-1", provider="provider.test"):
            pass
    records = [r for r in caplog.records if hasattr(r, "probatum_span")]
    assert len(records) == 2
    assert all("prompt" not in json.dumps(r.probatum_span).lower() for r in records)
    assert records[0].probatum_span["trace_id"] == records[1].probatum_span["trace_id"]


def test_sqlite_backup_restore_and_integrity(tmp_path: Path):
    source = tmp_path / "source.db"
    db = sqlite3.connect(source); db.execute("CREATE TABLE sample(value TEXT)"); db.execute("INSERT INTO sample VALUES('safe')"); db.commit(); db.close()
    backup = tmp_path / "backup.db"
    result = backup_database(str(source), backup)
    assert result["sha256"] and result["size_bytes"] > 0
    target = tmp_path / "restored.db"
    restored = restore_database(backup, str(target))
    assert restored["status"] == "completed"
    db = sqlite3.connect(target)
    assert db.execute("SELECT value FROM sample").fetchone()[0] == "safe"
    db.close()


def test_local_object_backup_restore_verifies_hashes(tmp_path: Path):
    source = tmp_path / "objects"; source.mkdir(); (source / "blob.bin").write_bytes(b"immutable-object")
    backup = tmp_path / "objects-backup"
    backup_local_objects(source, backup)
    target = tmp_path / "restored-objects"
    result = restore_local_objects(backup, target)
    assert result["status"] == "completed" and result["files"] == 1
    assert (target / "blob.bin").read_bytes() == b"immutable-object"


def test_local_object_restore_rejects_tampering(tmp_path: Path):
    source = tmp_path / "objects"; source.mkdir(); (source / "blob.bin").write_bytes(b"original")
    backup = tmp_path / "objects-backup"; backup_local_objects(source, backup)
    (backup / "blob.bin").write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="integrity mismatch"):
        restore_local_objects(backup, tmp_path / "restored")


def test_operational_alerts_are_durable_across_store_instances(tmp_path: Path):
    from probatum.kernel.store import Store
    db_path = str(tmp_path / "probatum.db")
    first = Store(db_path)
    first.record_operational_alert({"alert_id":"alert-1", "kind":"provider_outage", "severity":"critical",
                                    "fingerprint":"provider.example", "details":{"component":"provider.example"}})
    second = Store(db_path)
    rows = second.operational_alerts()
    assert rows[0]["alert_id"] == "alert-1"
    assert rows[0]["severity"] == "critical"


def test_tenant_shared_quota_is_enforced_across_owners(tmp_path: Path):
    from probatum.kernel.store import Store, StorageLimitExceeded
    store = Store(str(tmp_path / "tenant-budget.db"))
    tenant = "tenant:shared"
    store.set_usage_limit(tenant, "__tenant__", "model_calls", 1)
    store.consume_usage(tenant, "owner-a", "model_calls", count=1)
    with pytest.raises(StorageLimitExceeded):
        store.consume_usage(tenant, "owner-b", "model_calls", count=1)
    snapshot = store.usage_snapshot(tenant, "__tenant__")
    assert next(x for x in snapshot["counters"] if x["resource"] == "model_calls")["count"] == 1


def test_usage_attribution_is_task_node_and_provider_scoped(tmp_path: Path):
    from probatum.kernel.store import Store
    store = Store(str(tmp_path / "attribution.db"))
    store.record_usage_attribution(tenant_id="tenant:a", owner_id="a", task_id="task-1", node_id="node-2",
        provider="api.example", model="api.example/model-x", resource="model_tokens", amount=123, unit="tokens")
    rows = store.usage_attribution("tenant:a", "a")
    assert rows[0]["task_id"] == "task-1" and rows[0]["node_id"] == "node-2"
    assert rows[0]["provider"] == "api.example" and rows[0]["amount"] == 123


def test_task_budget_persists_across_worker_attempt_contexts(tmp_path: Path):
    from probatum.kernel.store import Store
    from probatum.kernel.task_budget import task_budget_context
    store = Store(str(tmp_path / "task-budget.db"))
    with task_budget_context("task-persisted", {"model_calls": 2}, store=store) as budget:
        budget.consume("model_calls", 1)
    with task_budget_context("task-persisted", {"model_calls": 2}, store=store) as budget:
        budget.consume("model_calls", 1)
        with pytest.raises(TaskBudgetExceeded):
            budget.consume("model_calls", 1)


def test_budget_exhaustion_finalizes_task_as_limited(tmp_path: Path):
    from probatum.kernel.store import Store
    from probatum.workers.service import TaskWorker
    from tests.fakes import Producer
    store = Store(str(tmp_path / "limited-task.db"))
    store.create("task-limited", "Complete a test task", owner_id="owner-1")
    worker = TaskWorker(store, Producer())
    worker._finalize_limited_task("task-limited", "model_tokens", "task budget exhausted")
    record = store.get("task-limited")
    assert record["state"] == "FINALIZED"
    assert record["outcome"] == "LIMITED"
