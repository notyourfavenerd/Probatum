"""Typed capability contract and execution context.

A capability is a registered, versioned unit of work. Implementations receive
only the task snapshot, store facade and model adapter required by this MVP;
external effects must be introduced through an explicit tool broker.
"""
from dataclasses import dataclass
import json
from typing import Callable

from probatum.kernel.llm import Model
from probatum.kernel.prompt_context import TaskPromptContextCache
from probatum.kernel.store import Store
from probatum.contracts.domain import CapabilityManifest


class NodeHalt(Exception):
    """A node cannot safely continue; the orchestrator must resolve the plan."""


class TaskStoreView:
    """Read-only, task-scoped storage view exposed to capabilities.

    A capability cannot browse another user's tasks or call arbitrary write
    methods on the persistence layer. Artifact creation remains orchestrator-owned.
    """

    def __init__(self, store: Store, task_id: str):
        self._store, self._task_id = store, task_id

    def _check(self, task_id: str) -> None:
        if task_id != self._task_id:
            raise PermissionError("capability attempted to read outside its task scope")

    def sources(self, task_id: str, with_text: bool = False) -> list[dict]:
        self._check(task_id)
        rows = self._store.sources(task_id, with_text=with_text)
        if not with_text:
            return rows
        packet = self._store.get(task_id).get("context_packet")
        # Preserve pre-v0.18 compatibility only when no packet exists. Once a
        # packet is present, an empty source range list is an explicit deny-all
        # decision (e.g. only snippets, quarantined files, or no usable context).
        if packet is None:
            return rows
        ranges = packet.get("source_ranges") or []
        if not ranges:
            return []
        permitted = {str(item.get("source_id")): item for item in ranges}
        selected = []
        for row in rows:
            source_range = permitted.get(str(row.get("source_id")))
            if not source_range:
                continue
            start, end = int(source_range.get("char_start", 0)), int(source_range.get("char_end", 0))
            text = str(row.get("text", ""))
            if start < 0 or end < start or start > len(text):
                continue
            selected.append({**row, "text": text[start:min(end, len(text))],
                             "context_packet_range": {"char_start": start, "char_end": min(end, len(text))}})
        return selected

    def artifacts(self, task_id: str, latest_only: bool = True) -> list[dict]:
        self._check(task_id)
        return self._store.artifacts(task_id, latest_only=latest_only)


@dataclass(frozen=True)
class Run:
    rec: dict
    store: TaskStoreView
    model: Model
    node_id: str | None = None
    shared_context: object | None = None

    @property
    def task_context_text(self) -> str:
        context = self.shared_context
        if context is None:
            context = TaskPromptContextCache(max_entries=1).get(self.rec)
        return str(getattr(context, "text", ""))

    def ask(self, system: str, user: str, schema):
        """Ask a worker model with the stable confirmed task prefix prepended.

        Capability-specific instructions remain after the cacheable prefix; dynamic
        data stays in the user message. This keeps source content out of the system
        role and gives compatible providers an exact, reusable task prefix.
        """
        context = self.shared_context
        if context is None:
            context = TaskPromptContextCache(max_entries=1).get(self.rec)
        if hasattr(context, "system_prompt"):
            system = context.system_prompt(system)
        return self.model.ask(system, user, schema)

    def _ancestor_ids(self) -> set[str]:
        if not self.node_id:
            return set()
        by_id = {str(n["id"]): n for n in (self.rec.get("plan") or {}).get("nodes", [])}
        if self.node_id not in by_id:
            raise NodeHalt(f"current node {self.node_id} is missing from the execution plan")
        ancestors: set[str] = set()
        pending = list(by_id[self.node_id].get("depends_on", []))
        while pending:
            current = str(pending.pop())
            if current in ancestors:
                continue
            ancestors.add(current)
            pending.extend(by_id.get(current, {}).get("depends_on", []))
        return ancestors

    def input_all(self, artifact_kind: str) -> list[dict]:
        """Return typed artifacts of this kind from transitive dependencies only."""
        ancestors = self._ancestor_ids()
        rows = [a for a in self.store.artifacts(self.rec["task_id"], latest_only=True)
                if a["node_id"] in ancestors and a["kind"] == artifact_kind]
        return [json.loads(a["content"]) for a in rows]

    def input(self, artifact_kind: str) -> dict:
        rows = self.input_all(artifact_kind)
        if not rows:
            raise NodeHalt(f"missing required upstream artifact of kind {artifact_kind}")
        if len(rows) > 1:
            raise NodeHalt(f"ambiguous upstream artifacts of kind {artifact_kind}; expected exactly one")
        return rows[0]

    def input_optional(self, artifact_kind: str) -> dict | None:
        rows = self.input_all(artifact_kind)
        if len(rows) > 1:
            raise NodeHalt(f"ambiguous optional upstream artifacts of kind {artifact_kind}")
        return rows[0] if rows else None

    def prior(self, node_id: str) -> dict:
        """Compatibility accessor for legacy capabilities; prefer typed input()."""
        for artifact in self.store.artifacts(self.rec["task_id"]):
            if artifact["node_id"] == node_id:
                return json.loads(artifact["content"])
        raise NodeHalt(f"missing output of dependency {node_id}")


@dataclass(frozen=True)
class Cap:
    version: str
    kind: str
    fn: Callable[[Run], tuple[str, dict]]
    description: str = ""
    required_context: tuple[str, ...] = ()
    tool_scopes: tuple[str, ...] = ()
    risk_class: str = "LOW"
    side_effect_level: str = "NONE"
    supports_parallel: bool = False
    idempotent: bool = True
    timeout_seconds: int = 60
    max_attempts: int = 3
    output_artifact_kinds: tuple[str, ...] = ()
    supported_task_families: tuple[str, ...] = ("*",)
    required_input_artifact_kinds: tuple[str, ...] = ()
    optional_input_artifact_kinds: tuple[str, ...] = ()
    composition_extension: bool = False
    requires_model: bool = True
    tags: tuple[str, ...] = ()

    def public_manifest(self, capability_id: str) -> dict:
        payload = {
            "capability_id": capability_id, "version": self.version, "kind": self.kind.upper(),
            "description": self.description, "required_context": list(self.required_context),
            "tool_scopes": list(self.tool_scopes), "risk_class": self.risk_class,
            "side_effect_level": self.side_effect_level, "supports_parallel": self.supports_parallel,
            "idempotent": self.idempotent, "timeout_seconds": self.timeout_seconds,
            "max_attempts": self.max_attempts, "output_artifact_kinds": list(self.output_artifact_kinds),
            "supported_task_families": list(self.supported_task_families),
            "required_input_artifact_kinds": list(self.required_input_artifact_kinds),
            "optional_input_artifact_kinds": list(self.optional_input_artifact_kinds),
            "composition_extension": self.composition_extension,
            "requires_model": self.requires_model, "tags": list(self.tags), "enabled": True,
        }
        return CapabilityManifest.model_validate(payload).model_dump(mode="json")
