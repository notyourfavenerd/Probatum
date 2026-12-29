"""Policy-enforcing broker for every registered external tool operation.

Tool handlers are application-registered and version-pinned. Calls require an
authenticated principal, a live task/tenant ownership check, explicit scope
consent, task/skill permission compatibility, schema validation, budget/rate
checks and an append-only action lifecycle.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import uuid
from typing import Any

from probatum.kernel.lease import LeaseLost, check_lease
from probatum.contracts.domain import ToolAction, ToolManifest
from probatum.kernel.store import Conflict, Store
from probatum.tools.fetch import FetchError, SafeWebFetcher
from probatum.tools.registry import ToolNotFound, ToolRegistry, validate_json_schema
from probatum.tools.search import Search, SearchError


class ToolExecutionError(RuntimeError):
    pass


class ToolTimeout(ToolExecutionError):
    """The tool did not return before its deadline; the outcome is UNKNOWN."""


class AmbiguousToolResult(Exception):
    """A handler knows a remote operation may have occurred but cannot confirm its result."""


class ToolOutcomeUnknown(ToolExecutionError):
    """The handler reported an ambiguous remote outcome; do not replay automatically."""


@dataclass(frozen=True)
class ToolPrincipal:
    actor_id: str
    tenant_id: str
    granted_scopes: frozenset[str] = field(default_factory=frozenset)
    task_permissions: frozenset[str] = field(default_factory=frozenset)
    approval_ref: str | None = None
    budget_units: int = 100
    # External write tools are disabled unless a deployment supplies a real
    # approval resolver that validates an exact, persisted operation approval.


def _json_safe(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return _json_safe(value.model_dump(mode="json"))
    if hasattr(value, "_asdict"):
        return _json_safe(value._asdict())
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(x) for x in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"tool returned unsupported value type: {type(value).__name__}")


class ToolBroker:
    def __init__(self, store: Store, search: Search | None = None, *, fetcher=None,
                 registry: ToolRegistry | None = None, approval_resolver=None):
        self.store, self.search = store, search
        self.fetcher = fetcher or SafeWebFetcher()
        self.registry = registry or self._default_registry(search, self.fetcher)
        self.approval_resolver = approval_resolver

    @staticmethod
    def _default_registry(search: Search | None, fetcher) -> ToolRegistry:
        registry = ToolRegistry()
        common_search = {
            "type": "object", "required": ["query"], "additionalProperties": False,
            "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 4000}},
        }
        common_search_out = {"type": "array", "items": {"type": "object", "required": ["url", "title", "text", "full"],
            "properties": {"url": {"type": "string"}, "title": {"type": "string"},
                           "text": {"type": "string"}, "full": {"type": "boolean"}}}}
        registry.register(ToolManifest(
            tool_id="web_search", version="1.1", description="Search the public web; results are untrusted source material.",
            input_schema=common_search, output_schema=common_search_out, required_scopes=["web_search:read"],
            access_class="READ", side_effect_level="NONE", timeout_seconds=40,
            rate_limit={"per_tenant": 40, "per_task": 8, "window_seconds": 60},
            cost_model={"unit": "provider_call", "provider": "tavily", "cost_units": 1, "max_per_task": 8,
                        "max_cost_per_task": 8, "max_cost_per_tenant": 200, "max_result_bytes": 1_000_000},
            idempotent=True, reconciliation="READ_ONLY_RETRY_SAFE", approval_required=False,
            secret_refs=["env:TAVILY_API_KEY"], supported_task_families=["research_report", "software_project_review"]),
            lambda data: list(search(data["query"])) if search else (_raise(SearchError("web search is not configured"))))
        fetch_schema = {"type": "object", "required": ["url"], "additionalProperties": False,
                        "properties": {"url": {"type": "string", "minLength": 8, "maxLength": 4000}}}
        fetch_output = {"type": "object", "required": ["url", "text", "content_type", "bytes_read", "full"],
            "properties": {"url": {"type": "string"}, "text": {"type": "string"},
                           "content_type": {"type": "string"}, "bytes_read": {"type": "integer"}, "full": {"type": "boolean"}},
            "additionalProperties": False}
        registry.register(ToolManifest(
            tool_id="web_fetch", version="1.0", description="Retrieve readable text from a public HTTP(S) page with SSRF and size limits.",
            input_schema=fetch_schema, output_schema=fetch_output, required_scopes=["web_fetch:read"],
            access_class="READ", side_effect_level="NONE", timeout_seconds=25,
            rate_limit={"per_tenant": 60, "per_task": 8, "window_seconds": 60},
            cost_model={"unit": "provider_call", "provider": "public_web", "cost_units": 1, "max_per_task": 8,
                        "max_cost_per_task": 8, "max_cost_per_tenant": 200, "max_result_bytes": 1_000_000},
            idempotent=True, reconciliation="READ_ONLY_RETRY_SAFE", approval_required=False,
            secret_refs=[], supported_task_families=["research_report", "structured_document_analysis", "software_project_review"]),
            fetcher)
        return registry

    @staticmethod
    def catalogue(task_family: str | None = None) -> list[dict]:
        return ToolBroker._default_registry(None, SafeWebFetcher()).catalogue(task_family)

    def public_catalogue(self, task_family: str | None = None) -> list[dict]:
        rows = self.registry.catalogue(task_family)
        for row in rows:
            row.pop("secret_refs", None)
            row["available"] = bool(self.search) if row.get("tool_id") == "web_search" else True
            if not row["available"]:
                row["availability_reason"] = "Search provider is not configured on this deployment."
        return rows

    def execute(self, task_id: str, tool_id: str, inputs: dict[str, Any], *, principal: ToolPrincipal,
                idempotency_key: str, version: str | None = None) -> dict[str, Any]:
        task = self.store.get_task(task_id, principal.actor_id)
        try:
            registered = self.registry.get(tool_id, version)
        except ToolNotFound:
            self._audit_denial(task_id, principal, tool_id, "TOOL_NOT_REGISTERED", inputs)
            raise
        manifest = registered.manifest
        if task.tenant_id != principal.tenant_id:
            self._audit_denial(task_id, principal, tool_id, "TENANT_MISMATCH", inputs)
            raise PermissionError("authenticated principal does not own the task and tenant")
        if tool_id == "web_search" and self.search is None:
            self._audit_denial(task_id, principal, tool_id, "TOOL_NOT_CONFIGURED", inputs)
            raise ToolExecutionError("web search is not configured on this deployment")
        persisted_grant = self.store.authorized_tool_grant(task_id, principal.actor_id, principal.tenant_id,
            tool_id, manifest.version, list(manifest.required_scopes))
        if persisted_grant is None:
            self._audit_denial(task_id, principal, tool_id, "MISSING_OR_EXPIRED_USER_GRANT", inputs)
            raise PermissionError("the user has not granted this exact tool version and scope for this task")
        if not set(manifest.required_scopes).issubset(set(persisted_grant.scopes)):
            self._audit_denial(task_id, principal, tool_id, "INSUFFICIENT_PERSISTED_SCOPE", inputs)
            raise PermissionError("the user grant does not include all required tool scopes")
        if not set(manifest.required_scopes).issubset(principal.granted_scopes):
            self._audit_denial(task_id, principal, tool_id, "PRINCIPAL_SCOPE_MISMATCH", inputs)
            raise PermissionError("the authenticated principal does not carry the granted tool scopes")
        task_payload = task.model_dump(mode="json")
        family = (task_payload.get("spec") or {}).get("task_family") or task_payload.get("task_family")
        if family and manifest.supported_task_families and family not in manifest.supported_task_families:
            self._audit_denial(task_id, principal, tool_id, "UNSUPPORTED_TASK_FAMILY", inputs)
            raise PermissionError("the registered tool does not support this task family")
        if not set(manifest.required_scopes).issubset(principal.task_permissions) and tool_id not in principal.task_permissions:
            self._audit_denial(task_id, principal, tool_id, "TASK_PERMISSION_MISSING", inputs)
            raise PermissionError("the task does not authorize this tool")
        contract_tools = set(task.contract.authorized_tools if task.contract else [])
        if contract_tools and not (tool_id in contract_tools or set(manifest.required_scopes).issubset(contract_tools)):
            self._audit_denial(task_id, principal, tool_id, "CONFIRMED_INTENT_SCOPE_MISSING", inputs)
            raise PermissionError("the confirmed intent contract does not authorize this tool")
        skill = (task.model_dump(mode="json").get("skill") or {})
        skill_manifest = skill.get("manifest") or {}
        if skill_manifest:
            granted_by_skill = set(skill_manifest.get("tool_permissions", []))
            if not set(manifest.required_scopes).issubset(granted_by_skill):
                self._audit_denial(task_id, principal, tool_id, "PINNED_SKILL_SCOPE_MISSING", inputs)
                raise PermissionError("the pinned skill version does not grant this tool scope")
        if manifest.access_class == "WRITE":
            if not manifest.approval_required or not principal.approval_ref or not self.approval_resolver:
                self._audit_denial(task_id, principal, tool_id, "WRITE_APPROVAL_UNAVAILABLE", inputs)
                raise PermissionError("write-capable tools are disabled without an exact persisted operation approval")
            if not self.approval_resolver(task_id, principal.actor_id, principal.approval_ref, tool_id, inputs):
                self._audit_denial(task_id, principal, tool_id, "EXACT_OPERATION_APPROVAL_MISMATCH", inputs)
                raise PermissionError("the supplied approval does not match this exact operation")
        validate_json_schema(inputs, manifest.input_schema, "input")
        cost_units = int(manifest.cost_model.get("cost_units", 1))
        if cost_units < 0 or cost_units > principal.budget_units:
            raise Conflict("tool cost exceeds the caller's remaining budget")
        limit = manifest.rate_limit or {}
        max_per_task = min(int(limit.get("per_task", 8)), int(manifest.cost_model.get("max_per_task", 8)))
        max_per_tenant = int(limit.get("per_tenant", 40))
        window_seconds = int(limit.get("window_seconds", 60))
        request_json = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        request_sha = hashlib.sha256(request_json.encode()).hexdigest()
        if not idempotency_key:
            raise ValueError("an idempotency key is required for tool execution")
        idempotency_digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
        reservation = self.store.reserve_tool_call(task_id=task_id, tenant_id=principal.tenant_id,
            tool_id=tool_id, idempotency_key=idempotency_digest, request_sha256=request_sha,
            max_per_task=max_per_task, max_per_tenant=max_per_tenant, window_seconds=window_seconds,
            cost_units=cost_units, max_cost_per_task=int(manifest.cost_model.get("max_cost_per_task", 100)),
            max_cost_per_tenant=int(manifest.cost_model.get("max_cost_per_tenant", 200)),
            retry_failed=bool(manifest.idempotent or manifest.reconciliation in {"READ_ONLY_RETRY_SAFE", "RECONCILIATION_CONFIRMED"}))
        if reservation.get("cached"):
            return {"tool_id": tool_id, "version": manifest.version, "output": json.loads(reservation["response_json"]),
                    "result_sha256": reservation["response_sha256"], "cached": True,
                    "action_id": reservation["action_id"], "cost_units": 0}
        action_id = reservation["action_id"]
        # Charge only a call that is about to run: cached replays and calls
        # refused by the reservation above cost nothing.
        try:
            self._charge(task_id, tool_id, principal, cost_units)
        except (Exception, LeaseLost):
            # The tool never ran, so do not leave the reservation STARTED.
            self.store.complete_tool_call(tenant_id=principal.tenant_id, task_id=task_id, tool_id=tool_id,
                idempotency_key=idempotency_digest, action_id=action_id, status="FAILED")
            raise
        now = datetime.now(timezone.utc).isoformat()
        common = dict(action_id=action_id, task_id=task_id, tool_id=tool_id, tool_version=manifest.version,
            scope=",".join(manifest.required_scopes), idempotency_key=idempotency_digest,
            authorized_by=principal.actor_id, user_grant_id=persisted_grant.grant_id,
            approval_ref=principal.approval_ref,
            request_sha256=request_sha, started_at=now,
            reconciliation_status="NOT_REQUIRED" if manifest.access_class == "READ" else "PENDING",
            cost_units=cost_units, cost_unit=str(manifest.cost_model.get("unit", "unit")),
            provider=str(manifest.cost_model.get("provider", "configured_adapter")))
        self.store.record_tool_action(ToolAction(status="STARTED", **common))
        self.store.append_event(task_id, "TOOL_CALL_STARTED", "USER", principal.actor_id,
            {"tool_id": tool_id, "tool_version": manifest.version, "scope": list(manifest.required_scopes),
             "action_id": action_id, "idempotency_key_sha256": hashlib.sha256(idempotency_key.encode()).hexdigest(),
             "request_sha256": request_sha, "cost_units": cost_units})
        try:
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="probatum-tool")
            future = executor.submit(registered.handler, inputs)
            try:
                raw_output = future.result(timeout=manifest.timeout_seconds)
            except FutureTimeout as exc:
                future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                self._finalize_action(task_id, principal, manifest, common, "UNKNOWN", error_type="ToolTimeout",
                                      action_id=action_id, idempotency_key=idempotency_digest)
                raise ToolTimeout(f"tool {tool_id} exceeded its execution deadline; outcome recorded as UNKNOWN") from exc
            except Exception:
                executor.shutdown(wait=True)
                raise
            else:
                executor.shutdown(wait=True)
            output = _json_safe(raw_output)
            validate_json_schema(output, manifest.output_schema, "output")
            serialized = json.dumps(output, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            max_bytes = int(manifest.cost_model.get("max_result_bytes", 1_000_000))
            if len(serialized.encode()) > max_bytes:
                raise ToolExecutionError("tool result exceeded its declared output-size limit")
            result_sha = hashlib.sha256(serialized.encode()).hexdigest()
            self.store.complete_tool_call(tenant_id=principal.tenant_id, task_id=task_id, tool_id=tool_id,
                idempotency_key=idempotency_digest, action_id=action_id, status="SUCCEEDED",
                response_json=serialized, response_sha256=result_sha)
            self.store.record_tool_action(ToolAction(status="SUCCEEDED", **{**common,
                "result_sha256": result_sha, "finished_at": datetime.now(timezone.utc).isoformat()}))
            self.store.append_event(task_id, "TOOL_CALL_COMPLETED", "SYSTEM", "tool_broker",
                {"tool_id": tool_id, "tool_version": manifest.version, "action_id": action_id,
                 "result_sha256": result_sha, "result_bytes": len(serialized.encode()), "cost_units": cost_units})
            return {"tool_id": tool_id, "version": manifest.version, "output": output,
                    "result_sha256": result_sha, "cached": False, "action_id": action_id, "cost_units": cost_units}
        except ToolTimeout:
            raise
        except AmbiguousToolResult as exc:
            self._finalize_action(task_id, principal, manifest, common, "UNKNOWN", error_type="AmbiguousToolResult",
                                  action_id=action_id, idempotency_key=idempotency_digest)
            raise ToolOutcomeUnknown(f"tool {tool_id} returned an ambiguous remote outcome; recorded as UNKNOWN") from exc
        except Exception as exc:
            try:
                self.store.complete_tool_call(tenant_id=principal.tenant_id, task_id=task_id, tool_id=tool_id,
                    idempotency_key=idempotency_digest, action_id=action_id, status="FAILED")
                self.store.record_tool_action(ToolAction(status="FAILED", **{**common,
                    "error_type": type(exc).__name__, "finished_at": datetime.now(timezone.utc).isoformat()}))
                self.store.append_event(task_id, "TOOL_CALL_FAILED", "SYSTEM", "tool_broker",
                    {"tool_id": tool_id, "tool_version": manifest.version, "action_id": action_id,
                     "error_type": type(exc).__name__})
            except Exception:
                # A failure to persist the terminal state intentionally leaves
                # STARTED in the durable ledger, which blocks unsafe replay.
                pass
            raise

    def _charge(self, task_id: str, tool_id: str, principal: ToolPrincipal, cost_units: int) -> None:
        from probatum.kernel.task_budget import current_budget, current_node_id
        check_lease()
        task_budget = current_budget()
        if task_budget:
            task_budget.consume("tool_cost", cost_units)
        if cost_units:
            self.store.consume_usage(principal.tenant_id, principal.actor_id, "tool_cost", cost_units=cost_units)
            self.store.record_usage_attribution(tenant_id=principal.tenant_id, owner_id=principal.actor_id,
                task_id=task_id, node_id=current_node_id(), provider="tool_broker", model=tool_id,
                resource="tool_cost", amount=cost_units, unit="cost_units")

    def _audit_denial(self, task_id: str, principal: ToolPrincipal, tool_id: str, reason: str, inputs: dict) -> None:
        """Record a hash-only denial event; never persist untrusted raw arguments."""
        try:
            request_sha = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":"),
                                          ensure_ascii=False).encode()).hexdigest()
            self.store.append_event(task_id, "TOOL_CALL_DENIED", "SYSTEM", "tool_broker",
                {"tool_id": str(tool_id)[:160], "actor_id": principal.actor_id,
                 "reason_code": reason, "request_sha256": request_sha})
        except Exception:
            # Authorization remains denied even when its audit write fails.
            pass

    def _finalize_action(self, task_id, principal, manifest, common, status, *, error_type, action_id, idempotency_key):
        self.store.complete_tool_call(tenant_id=principal.tenant_id, task_id=task_id, tool_id=manifest.tool_id,
            idempotency_key=idempotency_key, action_id=action_id, status=status)
        self.store.record_tool_action(ToolAction(status=status, **{**common,
            "error_type": error_type, "finished_at": datetime.now(timezone.utc).isoformat(),
            "reconciliation_status": "UNKNOWN" if status == "UNKNOWN" else common["reconciliation_status"]}))
        self.store.append_event(task_id, "TOOL_CALL_UNKNOWN" if status == "UNKNOWN" else "TOOL_CALL_FAILED",
            "SYSTEM", "tool_broker", {"tool_id": manifest.tool_id, "action_id": action_id,
            "error_type": error_type, "outcome": status})

    def web_search(self, task_id: str, query: str, *, principal: ToolPrincipal,
                   idempotency_key: str | None = None) -> list:
        if not query.strip():
            raise ValueError("search query cannot be empty")
        key = idempotency_key or ("web-search:" + hashlib.sha256(query.encode()).hexdigest())
        result = self.execute(task_id, "web_search", {"query": query}, principal=principal, idempotency_key=key)
        from probatum.tools.search import Hit
        return [Hit(**item) for item in result["output"]]

    def web_fetch(self, task_id: str, url: str, *, principal: ToolPrincipal,
                  idempotency_key: str | None = None) -> dict:
        key = idempotency_key or ("web-fetch:" + hashlib.sha256(url.encode()).hexdigest())
        return self.execute(task_id, "web_fetch", {"url": url}, principal=principal, idempotency_key=key)


def _raise(exc):
    raise exc
