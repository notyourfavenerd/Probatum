"""Version-pinned capability composition, typed DAG validation and deterministic fallback."""
from datetime import datetime, timezone
import re
import uuid

from probatum.orchestration.registry import CAPS, REGISTRY
from probatum.contracts.domain import ExecutionPlan
from probatum.kernel.task_families import TASK_FAMILIES
from probatum.orchestration.planner import propose_plan
from probatum.orchestration.workflow_intelligence import validate_workflow_intelligence

MAX_ATTEMPTS = 3
MAX_NODES = 32
MAX_PARALLEL_NODES = 4
CORE_NODE_CAPABILITIES = {
    "research": None,  # resolved from the selected task family
    "quote_check": "quote_validator",
    "write": "report_writer",
    "check": "citation_validator",
}


def _requires_outline(task_spec: dict) -> tuple[bool, str]:
    """Transparent plan heuristic; semantic sufficiency is not inferred here."""
    criteria = task_spec.get("criteria", task_spec.get("requirements", [])) or []
    deliverables = task_spec.get("required_deliverables", []) or []
    brief = str(task_spec.get("brief", "")).lower()
    triggers = ("comprehensive", "in-depth", "in depth", "step-by-step", "step by step",
                "detailed", "multi-part", "multi part", "compare", "evaluate", "audit", "architecture",
                "thorough", "systematic", "end-to-end", "end to end")
    if len(criteria) >= 3:
        return True, f"{len(criteria)} acceptance criteria require explicit section coverage"
    if len(deliverables) > 1:
        return True, f"{len(deliverables)} requested deliverables require a structured outline"
    matched = [term for term in triggers if term in brief]
    if matched:
        return True, "complexity terms detected: " + ", ".join(matched)
    return False, "compact request; direct evidence-to-report path is sufficient"


def _node(node_id: str, capability_id: str, depends_on: list[str], *, required: bool = True,
          capability_version: str | None = None, condition: dict | None = None) -> dict:
    cap = REGISTRY.get(capability_id)
    if capability_version is not None and capability_version != cap.version:
        raise ValueError(f"capability version mismatch for {capability_id}: requested {capability_version}, available {cap.version}")
    return {
        "id": node_id, "capability_id": capability_id, "capability_version": cap.version,
        "depends_on": list(depends_on), "required": required, "condition": condition,
        "status": "PENDING", "attempts": 0, "error": None, "artifact_id": None,
        "idempotency_key": None,
    }


def _standard_nodes(extractor: str, include_outline: bool) -> list[dict]:
    """Default composition includes two cheap, deterministic preflight capabilities."""
    nodes = [
        _node("requirements_map", "requirements_mapper", []),
        _node("source_inventory", "source_inventory", []),
        _node("research", extractor, []),
        _node("quote_check", "quote_validator", ["research"]),
    ]
    nodes.append(_node("requirements_coverage_mapper", "requirements_coverage_mapper",
                       ["requirements_map", "quote_check"]))
    writer_deps = ["quote_check", "requirements_map", "source_inventory", "requirements_coverage_mapper"]
    if include_outline:
        nodes.append(_node("outline_planner", "outline_planner", ["quote_check"]))
        writer_deps.append("outline_planner")
    nodes.extend([
        _node("write", "report_writer", writer_deps),
        _node("check", "citation_validator", ["write"]),
    ])
    return nodes


def _family_specific_nodes(family_id: str) -> list[dict]:
    """Reviewed deterministic graphs for v0.16 families that are not report-research workflows."""
    graphs = {
        "content_transformation": [
            ("transform", "content_transformation_worker", []),
            ("fidelity", "transformation_fidelity_validator", ["transform"]),
            ("render", "transformation_renderer", ["transform", "fidelity"]),
        ],
        "structured_data_analysis": [
            ("profile", "structured_data_profiler", []),
            ("narrative", "structured_data_narrative", ["profile"]),
            ("validate", "structured_data_validator", ["profile", "narrative"]),
        ],
        "project_planning": [
            ("plan", "project_planner", []),
            ("plan_validate", "project_plan_validator", ["plan"]),
            ("render", "project_plan_renderer", ["plan", "plan_validate"]),
        ],
        "reasoned_answer": [
            ("answer", "reasoning_worker", []),
            ("render", "reasoning_renderer", ["answer"]),
        ],
    }
    if family_id not in graphs:
        raise ValueError(f"no reviewed workflow graph for task family: {family_id}")
    return [_node(node_id, cap_id, deps) for node_id, cap_id, deps in graphs[family_id]]


def _nodes_from_rows(rows: list[dict]) -> list[dict]:
    nodes = []
    for row in rows:
        nodes.append(_node(str(row["id"]), str(row["capability_id"]), list(row.get("depends_on", [])),
                           required=bool(row.get("required", True)),
                           capability_version=row.get("capability_version"), condition=row.get("condition")))
    return nodes



def execution_waves(plan: dict) -> list[dict]:
    """Return topological execution waves for explainability and UI inspection.

    Runtime concurrency is a stricter subset: a node is parallelized only when its
    capability is marked parallel-safe and its model adapter supports concurrent calls.
    """
    by_id = {str(n["id"]): n for n in plan.get("nodes", [])}
    done: set[str] = set()
    waves: list[dict] = []
    while len(done) < len(by_id):
        ready = sorted(node_id for node_id, node in by_id.items()
                       if node_id not in done and set(map(str, node.get("depends_on", []))) <= done)
        if not ready:
            raise ValueError("cannot derive execution waves from a cyclic plan")
        safe = [node_id for node_id in ready
                if CAPS[by_id[node_id]["capability_id"]].supports_parallel
                and CAPS[by_id[node_id]["capability_id"]].side_effect_level == "NONE"]
        waves.append({"wave": len(waves) + 1, "node_ids": ready,
                      "parallel_safe_candidates": safe,
                      "max_parallel_nodes": int(plan.get("max_parallel_nodes", 1))})
        done.update(ready)
    return waves


def build_plan(task_spec: dict | None = None, skill_manifest: dict | None = None,
               assurance_profile: str | None = None, planner_model=None) -> dict:
    """Compose a supported task-family DAG or compile an approved skill graph."""
    if skill_manifest is not None:
        graph = skill_manifest.get("workflow_graph", {}).get("nodes", [])
        if not graph:
            raise ValueError("approved skill has no workflow graph")
        nodes = _nodes_from_rows(graph)
        plan_kind = "SKILL_EXECUTION"
        planning_mode = "APPROVED_SKILL_GRAPH"
        planning_reason = "approved skill graph is immutable and version-pinned"
        profile = assurance_profile or skill_manifest.get("assurance_profile", "STANDARD")
        family_id = skill_manifest.get("task_family", "reusable_skill")
        family_version = skill_manifest.get("task_family_version")
        planner_info = {"mode": planning_mode, "model": None, "rationale": planning_reason,
                        "fallback_reason": None, "selected_extensions": []}
    else:
        spec = task_spec or {}
        family_id = spec.get("task_family", "research_report")
        family = TASK_FAMILIES.get(family_id)
        if family is None:
            raise ValueError(f"unsupported task family: {family_id}")
        family_version = family.version
        brief = str(spec.get("brief", "")).lower()
        profile = assurance_profile or family.default_assurance_profile
        if any(x in brief for x in ("high confidence", "security audit", "production readiness audit")):
            profile = "STRICT"
        if family_id in {"content_transformation", "structured_data_analysis", "project_planning", "reasoned_answer"}:
            nodes = _family_specific_nodes(family_id)
            planning_mode = "REVIEWED_FAMILY_GRAPH"
            planning_reason = f"{family_id} uses its reviewed, family-specific execution and assurance path"
            planner_info = {"mode": planning_mode, "model": None, "rationale": planning_reason,
                            "fallback_reason": None, "selected_extensions": []}
            complex_task = False
        else:
            complex_task, complexity_reason = _requires_outline(spec)
            nodes = _standard_nodes(family.extractor_capability, complex_task)
            planning_mode = "RULE_BASED_ADAPTIVE"
            planning_reason = complexity_reason + "; composed with requirements and source preflight capabilities"
            planner_info = {"mode": planning_mode, "model": None, "rationale": planning_reason,
                            "fallback_reason": None,
                            "selected_extensions": ["requirements_mapper", "source_inventory", "requirements_coverage_mapper"]}
        if planner_model is not None and family_id in {"research_report", "structured_document_analysis", "software_project_review"}:
            proposed, planner_info = propose_plan(planner_model, family_id, family.extractor_capability,
                                                  spec, complex_task, profile)
            if proposed:
                # The final validators are stricter than the proposal check, so a
                # graph they reject must fall back rather than fail the task.
                try:
                    candidate = {"task_family": family_id, "task_family_version": family_version,
                                 "max_parallel_nodes": MAX_PARALLEL_NODES, "nodes": _nodes_from_rows(proposed)}
                    validate_plan(candidate)
                    validate_family_plan(candidate)
                except ValueError as exc:
                    proposed = None
                    planner_info = {**planner_info, "mode": "DETERMINISTIC_COMPOSITION_FALLBACK",
                                    "rationale": "proposed composition was invalid; deterministic composition used",
                                    "assurance_profile": profile, "selected_extensions": [],
                                    "fallback_reason": f"{type(exc).__name__}: {str(exc)[:240]}"}
            if proposed:
                nodes = candidate["nodes"]
                planning_mode = "LLM_BOUNDED"
                planning_reason = planner_info["rationale"]
                profile = planner_info["assurance_profile"]
            else:
                planning_mode = "RULE_BASED_FALLBACK"
                planning_reason = f"{complexity_reason}; deterministic composition fallback used: {planner_info.get('fallback_reason')}"
                nodes = _standard_nodes(family.extractor_capability, complex_task)
        plan_kind = family_id.upper() + ("_COMPLEX" if any(n["id"] == "outline_planner" for n in nodes) else "")
    plan = {
        "schema_version": "3.0", "plan_id": uuid.uuid4().hex, "plan_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(), "plan_kind": plan_kind,
        "task_family": family_id, "task_family_version": family_version,
        "assurance_profile": profile, "max_nodes": MAX_NODES, "max_attempts": MAX_ATTEMPTS,
        "max_parallel_nodes": MAX_PARALLEL_NODES,
        "composition_mode": "CAPABILITY_DAG", "planning_mode": planning_mode,
        "planning_reason": planning_reason, "planner": planner_info, "nodes": nodes,
        **({"execution_mode": "PLAN_ONLY"} if family_id == "project_planning" else {}),
    }
    validate_plan(plan)
    if family_id in TASK_FAMILIES:
        validate_family_plan(plan)
    return plan


def _ancestor_ids(node_id: str, by_id: dict[str, dict]) -> set[str]:
    found: set[str] = set()
    pending = list(by_id[node_id].get("depends_on", []))
    while pending:
        current = str(pending.pop())
        if current in found:
            continue
        found.add(current)
        pending.extend(by_id[current].get("depends_on", []))
    return found


def validate_family_plan(plan: dict) -> None:
    """Enforce mandatory assurance nodes while admitting reviewed composition extensions."""
    family_id = plan.get("task_family")
    family = TASK_FAMILIES.get(family_id)
    if family is None:
        raise ValueError(f"unknown task family in plan: {family_id}")
    if plan.get("task_family_version") != family.version:
        raise ValueError("task family version mismatch")
    rows = {str(n["id"]): n for n in plan.get("nodes", [])}
    family_graphs = {
        "content_transformation": {"transform": ("content_transformation_worker", []),
                                   "fidelity": ("transformation_fidelity_validator", ["transform"]),
                                   "render": ("transformation_renderer", ["transform", "fidelity"])},
        "structured_data_analysis": {"profile": ("structured_data_profiler", []),
                                     "narrative": ("structured_data_narrative", ["profile"]),
                                     "validate": ("structured_data_validator", ["profile", "narrative"])},
        "project_planning": {"plan": ("project_planner", []),
                             "plan_validate": ("project_plan_validator", ["plan"]),
                             "render": ("project_plan_renderer", ["plan", "plan_validate"])},
        "reasoned_answer": {"answer": ("reasoning_worker", []), "render": ("reasoning_renderer", ["answer"])},
    }
    if family_id in family_graphs:
        expected = family_graphs[family_id]
        if set(rows) != set(expected):
            raise ValueError(f"{family_id} plan must contain exactly its reviewed nodes: {sorted(expected)}")
        for node_id, (capability_id, dependencies) in expected.items():
            node = rows[node_id]
            if node.get("capability_id") != capability_id or list(node.get("depends_on", [])) != dependencies:
                raise ValueError(f"{family_id} node {node_id} does not match the reviewed capability/dependency contract")
            if node.get("required") is not True:
                raise ValueError(f"{family_id} node {node_id} must be required")
        if family_id == "project_planning" and plan.get("execution_mode") != "PLAN_ONLY":
            raise ValueError("project planning plans must enforce PLAN_ONLY")
        if family_id != "project_planning" and plan.get("execution_mode") is not None:
            raise ValueError("unexpected execution mode on non-planning family")
        return
    mandatory = {"research", "quote_check", "write", "check"}
    if not mandatory.issubset(rows):
        raise ValueError("task-family plan is missing a mandatory assurance path node")
    if any(rows[node_id].get("required") is not True for node_id in mandatory):
        raise ValueError("mandatory assurance nodes cannot be optional")
    expected_caps = {
        "research": family.extractor_capability,
        "quote_check": "quote_validator",
        "outline_planner": "outline_planner",
        "write": "report_writer",
        "check": "citation_validator",
        "requirements_map": "requirements_mapper",
        "source_inventory": "source_inventory",
        "requirements_coverage_mapper": "requirements_coverage_mapper",
    }
    base_ids = set(expected_caps) | mandatory
    for node_id, cap_id in expected_caps.items():
        if node_id in rows and rows[node_id].get("capability_id") != cap_id:
            raise ValueError(f"task-family node {node_id} uses an invalid capability")
    extension_ids = set(rows) - base_ids
    for node_id in extension_ids:
        node = rows[node_id]
        cap = REGISTRY.get(str(node.get("capability_id")))
        if not cap.composition_extension or node_id != node.get("capability_id"):
            raise ValueError(f"task-family plan contains an unapproved extension node: {node_id}")
        if not node.get("required"):
            raise ValueError(f"selected composition extension {node_id} must be required")
    expected_deps = {
        "research": [], "quote_check": ["research"],
        "outline_planner": ["quote_check"], "check": ["write"],
        "requirements_coverage_mapper": ["requirements_map", "quote_check"],
    }
    for node_id, deps in expected_deps.items():
        if node_id in rows and list(rows[node_id].get("depends_on", [])) != deps:
            raise ValueError(f"task-family node {node_id} has invalid dependencies")
    context_nodes = set(rows) - {"research", "quote_check", "outline_planner", "write", "check"}
    writer_deps = {"quote_check", *context_nodes}
    if "outline_planner" in rows:
        writer_deps.add("outline_planner")
    if set(rows["write"].get("depends_on", [])) != writer_deps:
        raise ValueError("writer must depend on quote verification and every selected composition context node")
    writer_cap = REGISTRY.get("report_writer")
    for node_id in context_nodes:
        node_cap = REGISTRY.get(rows[node_id]["capability_id"])
        if not node_cap.composition_extension:
            raise ValueError(f"context node {node_id} is not a registered composition extension")
        if not set(node_cap.output_artifact_kinds).issubset(set(writer_cap.optional_input_artifact_kinds)):
            raise ValueError(f"report_writer does not declare inputs for extension {node_id}")
        if node_id not in _ancestor_ids("write", rows):
            raise ValueError(f"composition extension {node_id} is not connected to the final deliverable")
    for node_id in ("requirements_map", "source_inventory"):
        if node_id in rows and list(rows[node_id].get("depends_on", [])):
            raise ValueError(f"{node_id} must be an independent preflight node")


def validate_plan(plan: dict) -> None:
    nodes_list = plan.get("nodes", [])
    max_parallel = plan.get("max_parallel_nodes", 1)
    if not isinstance(max_parallel, int) or max_parallel < 1 or max_parallel > 8:
        raise ValueError("max_parallel_nodes must be an integer between 1 and 8")
    if not nodes_list:
        raise ValueError("plan must contain at least one node")
    if len(nodes_list) > MAX_NODES:
        raise ValueError(f"plan exceeds maximum node count ({MAX_NODES})")
    nodes = {str(n.get("id")): n for n in nodes_list}
    if len(nodes) != len(nodes_list) or "None" in nodes:
        raise ValueError("duplicate or missing node ids")
    family_id = plan.get("task_family")
    for node_id, node in nodes.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", node_id):
            raise ValueError(f"invalid node id: {node_id}")
        cap_id = node.get("capability_id")
        if cap_id not in CAPS:
            raise ValueError(f"unregistered capability {cap_id}")
        cap = CAPS[cap_id]
        if node.get("capability_version") != cap.version:
            raise ValueError(f"capability version mismatch for {cap_id}")
        if family_id in TASK_FAMILIES and "*" not in cap.supported_task_families and family_id not in cap.supported_task_families:
            raise ValueError(f"capability {cap_id} is not registered for task family {family_id}")
        deps = list(node.get("depends_on", []))
        if len(deps) > 16 or len(deps) != len(set(deps)):
            raise ValueError(f"node {node_id} has invalid or excessive dependencies")
        if node_id in deps:
            raise ValueError(f"node {node_id} cannot depend on itself")
        if any(str(dep) not in nodes for dep in deps):
            raise ValueError(f"node {node_id} depends on a missing node")
        if node.get("attempts", 0) < 0:
            raise ValueError(f"node {node_id} has a negative attempt count")
        if node.get("status", "PENDING") not in {"PENDING", "READY", "RUNNING", "FAILED_RETRYABLE", "SUCCEEDED", "FAILED_FINAL", "WAITING_FOR_INPUT", "WAITING_FOR_APPROVAL", "SKIPPED", "CANCELLED"}:
            raise ValueError(f"node {node_id} has an invalid status")
        if not isinstance(node.get("required", True), bool):
            raise ValueError(f"node {node_id} required must be boolean")
    done: set[str] = set()
    while len(done) < len(nodes):
        ready = {i for i, node in nodes.items() if i not in done and set(map(str, node.get("depends_on", []))) <= done}
        if not ready:
            raise ValueError("plan has a dependency cycle")
        done |= ready
    # Validate typed artifact edges. Each capability's required input kinds must be
    # produced by at least one transitive dependency, never by unrelated sibling nodes.
    by_id = nodes
    for node_id, node in nodes.items():
        cap = CAPS[node["capability_id"]]
        ancestors = _ancestor_ids(node_id, by_id)
        available = {kind for ancestor in ancestors
                     for kind in CAPS[by_id[ancestor]["capability_id"]].output_artifact_kinds}
        missing = set(cap.required_input_artifact_kinds) - available
        if missing:
            raise ValueError(f"node {node_id} is missing required upstream artifact kinds: {sorted(missing)}")

    # Persisted adaptive execution controls are part of the validated plan contract.
    validate_workflow_intelligence(plan)
    # Full persisted plans carry immutable identity/timestamps. The manifest
    # validator also calls this function with a minimal graph-only projection;
    # validate that projection by supplying validation-local metadata without
    # mutating the caller's approved graph.
    typed_plan = {"plan_id": plan.get("plan_id", "validation-only-plan"),
                  "created_at": plan.get("created_at", "1970-01-01T00:00:00+00:00"), **plan}
    ExecutionPlan.model_validate(typed_plan)
