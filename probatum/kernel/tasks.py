"""Helpers for reading and updating task snapshots.

Older v0.7 code used a fixed KEEP allowlist. That silently dropped newly added
fields whenever a later layer saved the task. We now preserve every domain field
and strip only persistence-owned metadata.
"""
from probatum.kernel.state import Task

_RESERVED = {"task_id", "original_request", "state", "version"}


def task_from(rec: dict) -> Task:
    task = Task(rec["task_id"])
    task.state = rec["state"]
    return task


def carry(rec: dict, **changes) -> dict:
    payload = {k: v for k, v in rec.items() if k not in _RESERVED}
    payload.update(changes)
    return payload
