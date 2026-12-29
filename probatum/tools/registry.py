"""Central, version-pinned registry for executable external tools.

The registry is deterministic application policy: models can request a tool ID,
but cannot register tools, alter manifests, or supply executable handlers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from probatum.contracts.domain import ToolManifest


class ToolRegistrationError(ValueError):
    pass


class ToolNotFound(LookupError):
    pass


def validate_json_schema(value: Any, schema: dict[str, Any], path: str = "input") -> None:
    """Validate the bounded JSON-Schema subset supported by Probatum tool contracts."""
    if not isinstance(schema, dict):
        raise ValueError("tool schema must be an object")
    expected = schema.get("type")
    if expected:
        types = expected if isinstance(expected, list) else [expected]
        checks = {
            "object": lambda x: isinstance(x, dict),
            "array": lambda x: isinstance(x, list),
            "string": lambda x: isinstance(x, str),
            "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
            "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
            "boolean": lambda x: isinstance(x, bool),
            "null": lambda x: x is None,
        }
        if not any(t in checks and checks[t](value) for t in types):
            raise ValueError(f"{path} must be {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} is not an allowed value")
    if isinstance(value, dict):
        required = schema.get("required", [])
        missing = [key for key in required if key not in value]
        if missing:
            raise ValueError(f"{path} missing required field(s): {', '.join(missing)}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties", True) is False:
            extra = set(value) - set(properties)
            if extra:
                raise ValueError(f"{path} contains unsupported field(s): {', '.join(sorted(extra))}")
        for key, item in value.items():
            if key in properties:
                validate_json_schema(item, properties[key], f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10000):
            raise ValueError(f"{path} has an invalid item count")
        if "items" in schema:
            for index, item in enumerate(value):
                validate_json_schema(item, schema["items"], f"{path}[{index}]")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1_000_000):
            raise ValueError(f"{path} has an invalid string length")


_SCHEMA_KEYS = {"type", "enum", "required", "properties", "additionalProperties", "items",
                "minItems", "maxItems", "minLength", "maxLength"}
_SCHEMA_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def validate_schema_definition(schema: dict[str, Any], path: str = "schema", depth: int = 0) -> None:
    """Reject unsupported or dangerous schema constructs at registration time."""
    if depth > 16 or not isinstance(schema, dict):
        raise ToolRegistrationError(f"{path} must be an object within the schema depth limit")
    unknown = set(schema) - _SCHEMA_KEYS
    if unknown:
        raise ToolRegistrationError(f"{path} uses unsupported schema keyword(s): {', '.join(sorted(unknown))}")
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not types or any(t not in _SCHEMA_TYPES for t in types):
            raise ToolRegistrationError(f"{path}.type contains an unsupported type")
    if "enum" in schema and (not isinstance(schema["enum"], list) or len(schema["enum"]) > 100):
        raise ToolRegistrationError(f"{path}.enum must be a bounded array")
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or len(required) > 100 or any(not isinstance(x, str) or len(x) > 160 for x in required):
            raise ToolRegistrationError(f"{path}.required must be a bounded string array")
    props = schema.get("properties", {})
    if not isinstance(props, dict) or len(props) > 100:
        raise ToolRegistrationError(f"{path}.properties must be a bounded object")
    missing = set(schema.get("required", [])) - set(props)
    if missing:
        raise ToolRegistrationError(f"{path}.required references undefined properties")
    for name, child in props.items():
        if not isinstance(name, str) or not name or len(name) > 160:
            raise ToolRegistrationError(f"{path} has an invalid property name")
        validate_schema_definition(child, f"{path}.properties.{name}", depth + 1)
    if "items" in schema:
        validate_schema_definition(schema["items"], f"{path}.items", depth + 1)
    for key, low in (("minItems", 0), ("minLength", 0)):
        if key in schema and (not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < low):
            raise ToolRegistrationError(f"{path}.{key} must be a non-negative integer")
    for key in ("maxItems", "maxLength"):
        if key in schema and (not isinstance(schema[key], int) or isinstance(schema[key], bool) or schema[key] < 0 or schema[key] > 1_000_000):
            raise ToolRegistrationError(f"{path}.{key} is outside the supported limit")
    for lower, upper in (("minItems", "maxItems"), ("minLength", "maxLength")):
        if lower in schema and upper in schema and schema[lower] > schema[upper]:
            raise ToolRegistrationError(f"{path}.{lower} cannot exceed {upper}")


@dataclass(frozen=True)
class RegisteredTool:
    manifest: ToolManifest
    handler: Callable[[dict[str, Any]], Any]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[tuple[str, str], RegisteredTool] = {}
        self._active: dict[str, str] = {}

    def register(self, manifest: ToolManifest | dict, handler: Callable[[dict[str, Any]], Any], *, active: bool = True) -> None:
        spec = ToolManifest.model_validate(manifest)
        if not callable(handler):
            raise ToolRegistrationError("tool handler must be callable")
        validate_schema_definition(spec.input_schema, "input_schema")
        validate_schema_definition(spec.output_schema, "output_schema")
        if not spec.required_scopes or any(not scope or len(scope) > 160 for scope in spec.required_scopes):
            raise ToolRegistrationError("every registered tool must declare bounded, non-empty scopes")
        if not isinstance(spec.reconciliation, str) or not spec.reconciliation.strip() or len(spec.reconciliation) > 120:
            raise ToolRegistrationError("tool reconciliation policy must be a bounded non-empty declaration")
        if spec.access_class == "WRITE" and not spec.approval_required:
            raise ToolRegistrationError("write-capable tools must require approval")
        if spec.access_class == "WRITE" and spec.reconciliation in {"NONE", "READ_ONLY_RETRY_SAFE"}:
            raise ToolRegistrationError("write-capable tools must declare a write reconciliation/read-back policy")
        if spec.timeout_seconds < 1 or spec.timeout_seconds > 3600:
            raise ToolRegistrationError("tool timeout must be between 1 and 3600 seconds")
        for limit_name, value in spec.rate_limit.items():
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ToolRegistrationError(f"rate limit {limit_name!r} must be a positive integer")
        for cost_name in ("cost_units", "max_per_task", "max_cost_per_task", "max_cost_per_tenant", "max_result_bytes"):
            if cost_name in spec.cost_model and (not isinstance(spec.cost_model[cost_name], int)
                    or isinstance(spec.cost_model[cost_name], bool) or spec.cost_model[cost_name] < 0):
                raise ToolRegistrationError(f"cost model {cost_name!r} must be a non-negative integer")
        key = (spec.tool_id, spec.version)
        if key in self._tools:
            raise ToolRegistrationError(f"tool {spec.tool_id}@{spec.version} is already registered")
        if active and spec.tool_id in self._active:
            raise ToolRegistrationError(f"tool {spec.tool_id} already has an active version")
        if spec.side_effect_level not in {"NONE", "READ_ONLY", "REVERSIBLE", "EXTERNAL_WRITE"}:
            raise ToolRegistrationError("tool has an unsupported side-effect classification")
        if spec.access_class == "READ" and spec.side_effect_level not in {"NONE", "READ_ONLY"}:
            raise ToolRegistrationError("read-only tools cannot declare write side effects")
        if spec.access_class == "WRITE" and spec.side_effect_level not in {"REVERSIBLE", "EXTERNAL_WRITE"}:
            raise ToolRegistrationError("write tools must declare a write side-effect level")
        self._tools[key] = RegisteredTool(spec, handler)
        if active:
            self._active[spec.tool_id] = spec.version

    def get(self, tool_id: str, version: str | None = None) -> RegisteredTool:
        selected = version or self._active.get(tool_id)
        if not selected or (tool_id, selected) not in self._tools:
            raise ToolNotFound(f"tool {tool_id!r} is not registered at the requested version")
        return self._tools[(tool_id, selected)]

    def catalogue(self, task_family: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for tool_id, version in sorted(self._active.items()):
            manifest = self._tools[(tool_id, version)].manifest
            if task_family and manifest.supported_task_families and task_family not in manifest.supported_task_families:
                continue
            rows.append(manifest.model_dump(mode="json"))
        return rows

    def versions(self, tool_id: str) -> list[str]:
        return sorted(version for (name, version) in self._tools if name == tool_id)
