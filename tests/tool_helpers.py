"""Test helpers for explicit, task-scoped tool consent."""
from datetime import datetime, timedelta, timezone
import uuid

from probatum.contracts.domain import ToolGrant


def grant_tool(store, task_id: str, tool_id: str, scopes: list[str], version: str = "1.0"):
    task = store.get_task(task_id)
    now = datetime.now(timezone.utc)
    return store.add_tool_grant(ToolGrant(
        grant_id="tg_test_" + uuid.uuid4().hex[:16], task_id=task_id,
        tenant_id=task.tenant_id, owner_id=task.owner_id, tool_id=tool_id,
        tool_version=version, scopes=scopes, status="GRANTED", granted_by=task.owner_id,
        created_at=now.isoformat(), expires_at=(now + timedelta(days=30)).isoformat(),
        reason="Explicit test fixture consent."))
