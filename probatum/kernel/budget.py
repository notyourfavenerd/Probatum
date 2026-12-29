"""Task-scoped model metering for durable execution workers.

Provider-reported usage is preferred. Successful responses without usage metadata
receive a deterministic UTF-8-byte/4 estimate, clearly labelled as an estimate.
Failed calls are not guessed; any usage/cost the provider did report is still metered.
"""
from __future__ import annotations

import contextvars
import json
import math
from contextlib import contextmanager
from typing import Any

from probatum.kernel.lease import check_lease
from probatum.kernel.store import StorageLimitExceeded
from probatum.kernel.task_budget import current_budget, current_node_id, TaskBudgetExceeded, configured_limits

_USAGE_CONTEXT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "probatum_model_usage_context", default=None)


@contextmanager
def model_usage_context(task_id: str, owner_id: str, tenant_id: str):
    token = _USAGE_CONTEXT.set({"task_id": task_id, "owner_id": owner_id, "tenant_id": tenant_id})
    try:
        yield
    finally:
        _USAGE_CONTEXT.reset(token)


def _estimate_prompt_tokens(system: str, user: str, schema: type) -> int:
    """Estimate input size before a request so oversized prompts are rejected early."""
    try:
        schema_json = json.dumps(schema.model_json_schema(), sort_keys=True, separators=(",", ":"))
    except Exception:
        schema_json = ""
    return max(1, math.ceil(len((system + user + schema_json).encode("utf-8")) / 4))


def _estimate_tokens(system: str, user: str, schema: type, result: Any) -> int:
    schema_json = json.dumps(schema.model_json_schema(), sort_keys=True, separators=(",", ":"))
    if hasattr(result, "model_dump"):
        output = json.dumps(result.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    else:
        output = str(result)
    byte_count = len((system + user + schema_json + output).encode("utf-8"))
    return max(1, math.ceil(byte_count / 4))


class BudgetedModel:
    """Transparent Model proxy that meters calls and token use in task context."""
    def __init__(self, store, model):
        self.store, self.model = store, model

    @property
    def identity(self):
        return getattr(self.model, "identity", None)

    @property
    def supports_concurrent_requests(self):
        return bool(getattr(self.model, "supports_concurrent_requests", False))

    @property
    def last_usage_meter(self):
        return getattr(self, "_last_usage_meter", None)

    @property
    def last_usage(self):
        """Expose provider-reported usage to an enclosing model router."""
        return getattr(self.model, "last_usage", None)

    @property
    def last_route_metadata(self):
        return getattr(self.model, "last_route_metadata", {}) or {}

    def _record_usage(self, context, task_budget, system: str, user: str, schema, result, *, failed: bool) -> None:
        raw_usage = getattr(self.model, "last_usage", None) or {}
        total = raw_usage.get("total_tokens") if isinstance(raw_usage, dict) else None
        prompt = raw_usage.get("prompt_tokens") if isinstance(raw_usage, dict) else None
        completion = raw_usage.get("completion_tokens") if isinstance(raw_usage, dict) else None
        if isinstance(total, int) and total >= 0:
            tokens, method = total, "PROVIDER_REPORTED"
        elif isinstance(prompt, int) or isinstance(completion, int):
            tokens = max(0, prompt if isinstance(prompt, int) else 0) + max(0, completion if isinstance(completion, int) else 0)
            method = "PARTIAL_PROVIDER_REPORTED"
        elif failed:
            # A failed response without provider usage cannot be estimated reliably:
            # the request may have been rejected before inference or billed upstream.
            tokens, method = None, "NOT_REPORTED_AFTER_FAILURE"
        else:
            tokens, method = _estimate_tokens(system, user, schema, result), "UTF8_BYTES_DIV_4_ESTIMATE"

        cost = raw_usage.get("cost_microunits") if isinstance(raw_usage, dict) else None
        prompt_details = (raw_usage.get("prompt_tokens_details") or raw_usage.get("input_tokens_details") or {}) if isinstance(raw_usage, dict) else {}
        cached_input_tokens = (prompt_details.get("cached_tokens") or prompt_details.get("cache_read_tokens")
                               or raw_usage.get("cache_read_input_tokens", 0)) if isinstance(prompt_details, dict) else 0
        cache_write_tokens = (prompt_details.get("cache_write_tokens")
                              or raw_usage.get("cache_creation_input_tokens", 0)) if isinstance(prompt_details, dict) else 0
        cached_input_tokens = cached_input_tokens if isinstance(cached_input_tokens, int) and cached_input_tokens > 0 else 0
        cache_write_tokens = cache_write_tokens if isinstance(cache_write_tokens, int) and cache_write_tokens > 0 else 0
        self._last_usage_meter = {
            "task_id": context["task_id"], "node_id": current_node_id(), "model": self.identity,
            "model_calls": 1, "tokens": tokens, "provider_cost_microunits": cost if isinstance(cost, int) else None,
            "prompt_tokens": prompt, "completion_tokens": completion,
            "cached_input_tokens": cached_input_tokens, "cache_write_tokens": cache_write_tokens, "method": method,
            "failed": failed, "routing": self.last_route_metadata,
        }

        # Record actual spend before surfacing either provider failure or quota overrun.
        overruns: list[Exception] = []
        provider = str(self.identity or "unknown")
        spent = []
        if isinstance(tokens, int) and tokens >= 0:
            spent.append(("model_tokens", tokens, "tokens", {"count": tokens}))
        if isinstance(cost, int) and cost >= 0:
            spent.append(("provider_cost", cost, "microunits", {"cost_units": cost}))

        for resource, amount, unit, usage in spent:
            try:
                self.store.consume_usage(context["tenant_id"], context["owner_id"], resource,
                                         already_spent=True, **usage)
            except StorageLimitExceeded as exc:
                overruns.append(exc)

            provider_rows = (self.last_route_metadata or {}).get("provider_usage", [])
            attributed = False
            for row in provider_rows if isinstance(provider_rows, list) else []:
                row_usage = row.get("usage") if isinstance(row, dict) else None
                model_id = str(row.get("model", "")) if isinstance(row, dict) else ""
                if not model_id or not isinstance(row_usage, dict):
                    continue
                raw_amount = row_usage.get("total_tokens") if resource == "model_tokens" else row_usage.get("cost_microunits")
                if not isinstance(raw_amount, int) or raw_amount <= 0:
                    continue
                self.store.record_usage_attribution(
                    tenant_id=context["tenant_id"], owner_id=context["owner_id"],
                    task_id=context["task_id"], node_id=current_node_id(), provider=model_id.split("/")[0],
                    model=model_id, resource=resource, amount=raw_amount, unit=unit)
                attributed = True
            if not attributed and amount > 0:
                self.store.record_usage_attribution(
                    tenant_id=context["tenant_id"], owner_id=context["owner_id"],
                    task_id=context["task_id"], node_id=current_node_id(), provider=provider.split("/")[0],
                    model=provider, resource=resource, amount=amount, unit=unit)
            if task_budget:
                try:
                    task_budget.record_spent(resource, amount)
                except TaskBudgetExceeded as exc:
                    overruns.append(exc)
            elif resource == "model_tokens":
                # Intent/context requests occur before the durable worker context;
                # charge them to the same persistent per-task budget.
                limit = configured_limits().get("model_tokens")
                if limit is not None:
                    try:
                        self.store.consume_task_budget(context["task_id"], "model_tokens", amount,
                                                       limit, already_spent=True)
                    except StorageLimitExceeded as exc:
                        overruns.append(exc)
        # Keep input and output token counts visible for optimization. These are
        # attribution-only records; model_tokens remains the quota-bearing total.
        provider_rows = (self.last_route_metadata or {}).get("provider_usage", [])
        usage_sources = []
        for row in provider_rows if isinstance(provider_rows, list) else []:
            row_usage = row.get("usage") if isinstance(row, dict) else None
            model_id = str(row.get("model", "")) if isinstance(row, dict) else ""
            if model_id and isinstance(row_usage, dict):
                usage_sources.append((model_id, row_usage))
        if not usage_sources and isinstance(raw_usage, dict):
            usage_sources.append((provider, raw_usage))
        for model_id, usage in usage_sources:
            prompt_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
            cache_fields = {}
            if isinstance(prompt_details, dict):
                if "cached_tokens" in prompt_details:
                    cache_fields["cached_input_tokens"] = prompt_details.get("cached_tokens")
                elif "cache_read_tokens" in prompt_details:
                    cache_fields["cached_input_tokens"] = prompt_details.get("cache_read_tokens")
                if "cache_write_tokens" in prompt_details:
                    cache_fields["cache_write_tokens"] = prompt_details.get("cache_write_tokens")
            if "cached_input_tokens" not in cache_fields and "cache_read_input_tokens" in usage:
                cache_fields["cached_input_tokens"] = usage.get("cache_read_input_tokens")
            if "cache_write_tokens" not in cache_fields and "cache_creation_input_tokens" in usage:
                cache_fields["cache_write_tokens"] = usage.get("cache_creation_input_tokens")
            for provider_key, resource_name in (("prompt_tokens", "input_tokens"),
                                                ("completion_tokens", "output_tokens")):
                amount = usage.get(provider_key)
                if isinstance(amount, int) and amount >= 0:
                    self.store.record_usage_attribution(
                        tenant_id=context["tenant_id"], owner_id=context["owner_id"],
                        task_id=context["task_id"], node_id=current_node_id(),
                        provider=model_id.split("/")[0], model=model_id,
                        resource=resource_name, amount=amount, unit="tokens")
            for resource_name, amount in cache_fields.items():
                if isinstance(amount, int) and amount >= 0:
                    self.store.record_usage_attribution(
                        tenant_id=context["tenant_id"], owner_id=context["owner_id"],
                        task_id=context["task_id"], node_id=current_node_id(),
                        provider=model_id.split("/")[0], model=model_id,
                        resource=resource_name, amount=amount, unit="tokens")
        if overruns:
            raise overruns[0]

    def ask(self, system: str, user: str, schema):
        check_lease()  # do not start a paid call for a job we no longer own
        result = self._metered_ask(system, user, schema)
        check_lease()  # usage is recorded; discard a result we may no longer use
        return result

    def _metered_ask(self, system: str, user: str, schema):
        context = _USAGE_CONTEXT.get()
        task_budget = current_budget()
        self._last_usage_meter = None
        # Refuse requests that cannot fit even their estimated input before
        # contacting the provider. Actual input+output usage is charged later.
        projected_input = _estimate_prompt_tokens(system, user, schema)
        if task_budget:
            task_budget.require_capacity("model_tokens", projected_input)
        elif context:
            limit = configured_limits().get("model_tokens")
            used = self.store.task_budget_usage(context["task_id"], "model_tokens")
            if limit is not None and used + projected_input > limit:
                raise StorageLimitExceeded(f"task budget exhausted: model_tokens ({used + projected_input}>{limit})")

        # Check quota and reserve one logical model request before provider IO.
        # Provider retries/fallback attempts are visible in route metadata but do
        # not multiply this logical-call count.
        if context:
            self.store.require_quota(context["tenant_id"], context["owner_id"], "model_calls")
            if task_budget is None:
                # A completed request may cross the tenant token quota because
                # actual provider usage is only known afterward. Block later calls.
                self.store.require_quota(context["tenant_id"], context["owner_id"], "model_tokens")
        if task_budget:
            task_budget.consume("model_calls", 1)
        elif context:
            call_limit = configured_limits().get("model_calls")
            if call_limit is not None:
                self.store.consume_task_budget(context["task_id"], "model_calls", 1, call_limit)
        if context:
            self.store.consume_usage(context["tenant_id"], context["owner_id"], "model_calls", count=1)
            provider = str(self.identity or "unknown")
            self.store.record_usage_attribution(
                tenant_id=context["tenant_id"], owner_id=context["owner_id"], task_id=context["task_id"],
                node_id=current_node_id(), provider=provider.split("/")[0], model=provider,
                resource="model_calls", amount=1, unit="calls")
        try:
            result = self.model.ask(system, user, schema)
        except Exception:
            if context:
                self._record_usage(context, task_budget, system, user, schema, None, failed=True)
            raise
        if context:
            self._record_usage(context, task_budget, system, user, schema, result, failed=False)
        return result
