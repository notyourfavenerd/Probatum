"""Which models actually answered, persisted per task.

A router's ``identity`` is only the model that answered its most recent call on
this thread. Independence has to rest on every model that wrote or judged the
task, including across repairs, failover, threads and resumed processes, so each
successful call is appended to the task's audit log.
"""
from __future__ import annotations

from probatum.kernel.llm import identity

PRODUCER, JUDGE = "PRODUCER", "JUDGE"
EVENT = "MODEL_ANSWERED"


class Witness:
    """Model proxy that records which model answered each call."""
    def __init__(self, model, store, task_id: str, role: str):
        self.model, self.store, self.task_id, self.role = model, store, task_id, role

    def __getattr__(self, name):
        return getattr(self.model, name)

    def ask(self, system, user, schema):
        result = self.model.ask(system, user, schema)
        # Read on the same thread as the call: router identity is thread-local.
        self.store.append_event(self.task_id, EVENT, "SYSTEM", "model_provenance",
                                {"role": self.role, "model": identity(self.model)})
        return result


def answered(store, task_id: str, role: str) -> set:
    return {e["payload"].get("model") for e in store.audit_events(task_id)
            if e["event_type"] == EVENT and e["payload"].get("role") == role}


def actual_independence(store, task_id: str) -> str:
    writers, judges = answered(store, task_id, PRODUCER), answered(store, task_id, JUDGE)
    if not writers or not judges:
        return "NOT_ESTABLISHED"
    if None in writers | judges or writers & judges:
        return "SAME_MODEL"
    providers = lambda ids: {x.split("/")[0] for x in ids}
    return "SAME_PROVIDER_DIFFERENT_MODEL" if providers(writers) & providers(judges) else "SEPARATE_PROVIDER"
