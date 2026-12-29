"""Regression: only a tool call that actually runs is charged."""
import pytest

from probatum.kernel.store import Conflict, StorageLimitExceeded
from probatum.tools.broker import ToolBroker
from probatum.tools.registry import ToolRegistry
from tests.test_v019_tools import grant_tool, make_store, manifest, principal


def setup(tmp_path, per_task=10):
    store, ran, registry = make_store(tmp_path), [], ToolRegistry()
    registry.register(manifest(per_task=per_task),
                      lambda data: ran.append(1) or {"value": data["value"]})
    grant_tool(store, "task-a")
    broker, who = ToolBroker(store, registry=registry), principal(store, scopes=("unit:read",))

    def call(key):
        return broker.execute("task-a", "unit_tool", {"value": "x"}, principal=who, idempotency_key=key)

    def charged():
        rows = store.usage_snapshot(who.tenant_id, who.actor_id)["counters"]
        return sum(row["cost_units"] for row in rows if row["resource"] == "tool_cost")

    return store, ran, call, charged


def test_cached_replay_is_free(tmp_path):
    _, ran, call, charged = setup(tmp_path)
    for _ in range(5):
        call("same")
    assert (len(ran), charged()) == (1, 1)


def test_refused_call_is_free(tmp_path):
    _, ran, call, charged = setup(tmp_path, per_task=1)
    call("first")
    with pytest.raises(Conflict):
        call("second")
    assert (len(ran), charged()) == (1, 1)


def test_failed_charge_runs_nothing_and_can_be_retried(tmp_path, monkeypatch):
    store, ran, call, charged = setup(tmp_path)
    real = store.consume_usage

    def over_quota(*args, **kwargs):
        raise StorageLimitExceeded("tool_cost quota exceeded")

    monkeypatch.setattr(store, "consume_usage", over_quota)
    with pytest.raises(StorageLimitExceeded):
        call("k")
    assert ran == []
    monkeypatch.setattr(store, "consume_usage", real)
    call("k")
    assert (len(ran), charged()) == (1, 1)
