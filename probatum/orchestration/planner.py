"""Bounded model-assisted capability composition and DAG proposal validation."""
import re
from typing import Literal

from pydantic import BaseModel, Field

from probatum.kernel.llm import Model, identity
from probatum.orchestration.registry import REGISTRY


class ProposedNode(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    capability_id: str = Field(min_length=1, max_length=80)
    depends_on: list[str] = Field(default_factory=list, max_length=16)
    required: bool = True


class PlanProposal(BaseModel):
    nodes: list[ProposedNode] = Field(min_length=4, max_length=16)
    assurance_profile: Literal["LIGHT", "STANDARD", "STRICT"] = "STANDARD"
    rationale: str = Field(min_length=1, max_length=500)


PLANNER_SYSTEM = """You are Probatum's bounded capability-composition planner. Compose a small directed acyclic
workflow using ONLY the exact registered capabilities and node templates supplied by the application.
Do not invent agents, capabilities, tools, code, identifiers, side effects, or external actions.

The following core nodes are mandatory and must retain exact identities, capabilities and edges:
- research: the family-specific extractor, depends_on=[]
- quote_check: quote_validator, depends_on=[research]
- write: report_writer, depends_on=[quote_check] plus any included optional context nodes
- check: citation_validator, depends_on=[write]

outline_planner is optional, but if present it must depend on quote_check and write must depend on it.
A composition extension must use node id equal to its capability_id, must be registered for this task family,
and must be connected only through declared artifact dependencies. Do not duplicate a capability node.
A node may not be made optional if a downstream required node needs its artifact. Preserve every required
assurance stage. Never weaken the assurance profile requested by deterministic policy; preserve it or strengthen it.
Prefer compact graphs. Parallelize only independent capabilities explicitly marked parallel-safe in the catalogue.
Return complete node definitions and a concise rationale."""


def _validate_proposal(rows: list[dict], extractor_capability: str, required_outline: bool,
                       family_id: str) -> None:
    ids = [str(row.get("id")) for row in rows]
    if len(ids) != len(set(ids)):
        raise ValueError("planner proposed duplicate node ids")
    mapping = {str(row["id"]): row for row in rows}
    required = {"research", "quote_check", "write", "check"}
    if not required.issubset(mapping):
        raise ValueError("planner omitted a mandatory assurance node")
    if mapping["research"].get("capability_id") != extractor_capability:
        raise ValueError("planner changed the task-family extractor")
    if mapping["quote_check"].get("capability_id") != "quote_validator":
        raise ValueError("planner changed the quote validator")
    if mapping["write"].get("capability_id") != "report_writer":
        raise ValueError("planner changed the report writer")
    if mapping["check"].get("capability_id") != "citation_validator":
        raise ValueError("planner changed the citation validator")
    if list(mapping["research"].get("depends_on", [])) != []:
        raise ValueError("research extractor must not depend on a later-stage node")
    if list(mapping["quote_check"].get("depends_on", [])) != ["research"]:
        raise ValueError("quote validator must depend on the extractor")
    if list(mapping["check"].get("depends_on", [])) != ["write"]:
        raise ValueError("citation validator must depend on the final report")
    if required_outline and "outline_planner" not in mapping:
        raise ValueError("planner omitted a required outline stage")
    if "outline_planner" in mapping:
        if mapping["outline_planner"].get("capability_id") != "outline_planner" or list(mapping["outline_planner"].get("depends_on", [])) != ["quote_check"]:
            raise ValueError("planner proposed an invalid outline stage")
    allowed = REGISTRY.for_family(family_id)
    optional_ids = set(mapping) - required - {"outline_planner"}
    for node_id in optional_ids:
        row = mapping[node_id]
        cap_id = str(row.get("capability_id"))
        cap = allowed.get(cap_id)
        alias_ok = node_id == "requirements_map" and cap_id == "requirements_mapper"
        if not cap or not cap.composition_extension or (node_id != cap_id and not alias_ok):
            raise ValueError(f"planner introduced an unapproved composition extension: {node_id}/{cap_id}")
        if row.get("required") is not True:
            raise ValueError(f"registered composition extension {cap_id} must remain required when selected")
    expected_writer_deps = ["quote_check"]
    if "outline_planner" in mapping:
        expected_writer_deps.append("outline_planner")
    expected_writer_deps.extend(sorted(optional_ids))
    if set(mapping["write"].get("depends_on", [])) != set(expected_writer_deps):
        raise ValueError("writer dependencies must include all selected context nodes and no unapproved nodes")
    # Generic structural constraints: valid IDs, bounded edges and acyclic graph.
    for node_id, row in mapping.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", node_id):
            raise ValueError(f"invalid node id: {node_id}")
        deps = list(row.get("depends_on", []))
        if len(deps) != len(set(deps)) or len(deps) > 16:
            raise ValueError(f"invalid dependencies for {node_id}")
        if node_id in deps or any(d not in mapping for d in deps):
            raise ValueError(f"invalid or missing dependency for {node_id}")
    done: set[str] = set()
    while len(done) < len(mapping):
        ready = {k for k, row in mapping.items() if k not in done and set(row.get("depends_on", [])) <= done}
        if not ready:
            raise ValueError("planner proposed a dependency cycle")
        done |= ready


def propose_plan(model: Model, family_id: str, extractor_capability: str, task_spec: dict,
                 required_outline: bool, assurance_profile: str) -> tuple[list[dict] | None, dict]:
    allowed_caps = REGISTRY.for_family(family_id)
    allowed = [{
        "capability_id": key, "version": cap.version, "description": cap.description,
        "output_artifact_kinds": list(cap.output_artifact_kinds),
        "required_input_artifact_kinds": list(cap.required_input_artifact_kinds),
        "optional_input_artifact_kinds": list(cap.optional_input_artifact_kinds),
        "composition_extension": cap.composition_extension,
        "parallel_safe": cap.supports_parallel and cap.side_effect_level == "NONE",
        "tags": list(cap.tags),
    } for key, cap in sorted(allowed_caps.items())]
    user = (
        f"TASK FAMILY: {family_id}\nGOAL: {str(task_spec.get('brief', ''))[:2000]}\n"
        f"ACCEPTANCE CRITERIA: {task_spec.get('criteria', [])!r}\n"
        f"REQUIRED OUTLINE: {required_outline}\nREQUIRED ASSURANCE PROFILE: {assurance_profile}\n"
        f"REGISTERED CAPABILITY CATALOGUE: {allowed}\n"
        "Compose the core nodes and add deterministic composition extensions only when they improve traceability or requirement coverage. "
        "If requirements_mapper or source_inventory are selected, include them as root nodes and make write depend on them. "
        "If outline_planner is selected, write must depend on it. Return all nodes, including the mandatory assurance path."
    )
    try:
        result = model.ask(PLANNER_SYSTEM, user, PlanProposal)
        if not isinstance(result, PlanProposal):
            result = PlanProposal.model_validate(result)
        rows = [x.model_dump() for x in result.nodes]
        _validate_proposal(rows, extractor_capability, required_outline, family_id)
        profile_rank = {"LIGHT": 0, "STANDARD": 1, "STRICT": 2}
        selected_profile = result.assurance_profile if profile_rank[result.assurance_profile] >= profile_rank[assurance_profile] else assurance_profile
        return rows, {"mode": "LLM_COMPOSED", "model": identity(model), "rationale": result.rationale,
                      "assurance_profile": selected_profile, "fallback_reason": None,
                      "selected_extensions": sorted(set(rows_by_id(rows)) - {"research", "quote_check", "outline_planner", "write", "check"})}
    except Exception as exc:  # fall back to a reviewed deterministic composition
        return None, {"mode": "DETERMINISTIC_COMPOSITION_FALLBACK", "model": identity(model),
                      "rationale": "bounded capability composition was unavailable or invalid; deterministic composition used",
                      "assurance_profile": assurance_profile,
                      "fallback_reason": f"{type(exc).__name__}: {str(exc)[:240]}",
                      "selected_extensions": []}


def rows_by_id(rows: list[dict]) -> dict[str, dict]:
    return {str(row["id"]): row for row in rows}
