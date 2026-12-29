"""Reviewed built-in capability registry. User code is never imported dynamically."""
import re
from dataclasses import dataclass
from typing import Iterable

from probatum.agents.research import research
from probatum.agents.document_analysis import document_analysis
from probatum.agents.software_review import software_project_review
from probatum.agents.outline import outline_planner
from probatum.agents.writer import report_writer
from probatum.capabilities.base import Cap
from probatum.capabilities.builtin import requirements_mapper, requirements_coverage_mapper, source_inventory
from probatum.validators.citations import citation_validator
from probatum.validators.quotes import quote_validator
from probatum.agents.v016 import (reasoning_renderer, reasoning_worker, content_transformation_worker, transformation_fidelity_validator, transformation_renderer,
    structured_data_profiler, structured_data_narrative, structured_data_validator,
    project_planner, project_plan_validator, project_plan_renderer)


@dataclass(frozen=True)
class CapabilityRegistry:
    """Reviewed registry view with task-family and composition discovery."""
    capabilities: dict[str, Cap]

    def get(self, capability_id: str) -> Cap:
        try:
            return self.capabilities[capability_id]
        except KeyError:
            raise ValueError(f"unregistered capability: {capability_id}") from None

    def for_family(self, family_id: str, *, composable_only: bool = False) -> dict[str, Cap]:
        return {key: cap for key, cap in sorted(self.capabilities.items())
                if ("*" in cap.supported_task_families or family_id in cap.supported_task_families)
                and (not composable_only or cap.composition_extension)}

    def catalogue(self, family_id: str | None = None) -> list[dict]:
        rows = self.capabilities.items() if family_id is None else self.for_family(family_id).items()
        return [cap.public_manifest(key) for key, cap in sorted(rows)]

    def validate_id(self, capability_id: str) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", capability_id):
            raise ValueError("capability id must be a stable lowercase snake_case identifier")


ALL_FAMILIES = ("research_report", "structured_document_analysis", "software_project_review", "content_transformation", "structured_data_analysis", "project_planning", "reasoned_answer")
EVIDENCE_FAMILIES = ("research_report", "structured_document_analysis", "software_project_review")

CAPS: dict[str, Cap] = {
    "research_worker": Cap("1.0", "agent", research, "Extract source-grounded findings for research tasks.",
        required_context=("usable_sources",), tool_scopes=("files:read", "web_search:read"),
        output_artifact_kinds=("findings",), supported_task_families=("research_report",),
        supports_parallel=True, tags=("extract", "evidence", "research")),
    "document_analysis_worker": Cap("1.0", "agent", document_analysis,
        "Analyze supplied documents and extract source-grounded findings, requirements, conflicts and gaps.",
        required_context=("usable_documents",), tool_scopes=("files:read",),
        output_artifact_kinds=("findings",), supported_task_families=("structured_document_analysis",),
        supports_parallel=True, tags=("extract", "evidence", "documents")),
    "software_project_review_worker": Cap("1.0", "agent", software_project_review,
        "Perform static, evidence-grounded review of supplied software source files; never executes uploaded code.",
        required_context=("usable_code_sources",), tool_scopes=("files:read",), risk_class="MEDIUM",
        output_artifact_kinds=("findings",), supported_task_families=("software_project_review",),
        supports_parallel=True, tags=("extract", "evidence", "software", "static-analysis")),
    "quote_validator": Cap("1.0", "validator", quote_validator,
        "Verify that quoted passages exist in saved source snapshots.",
        required_context=("usable_sources",), output_artifact_kinds=("validation",),
        supported_task_families=EVIDENCE_FAMILIES, required_input_artifact_kinds=("findings",),
        tags=("validate", "evidence-integrity")),
    "outline_planner": Cap("1.0", "agent", outline_planner,
        "Create a criteria-mapped structure from verified findings for complex deliverables.",
        output_artifact_kinds=("outline",), supported_task_families=EVIDENCE_FAMILIES,
        required_input_artifact_kinds=("validation",), supports_parallel=True,
        tags=("structure", "planning")),
    "report_writer": Cap("1.0", "agent", report_writer,
        "Produce a structured deliverable from verified findings and optional planning context.",
        output_artifact_kinds=("report",), supported_task_families=EVIDENCE_FAMILIES,
        required_input_artifact_kinds=("validation",),
        optional_input_artifact_kinds=("outline", "source_inventory", "requirement_map", "coverage_matrix"),
        tags=("transform", "deliverable")),
    "citation_validator": Cap("1.1", "validator", citation_validator,
        "Check citation integrity and factual sentence coverage.",
        output_artifact_kinds=("validation",), supported_task_families=EVIDENCE_FAMILIES,
        required_input_artifact_kinds=("report", "validation"), tags=("validate", "citation-integrity")),
    "requirements_mapper": Cap("1.0", "transform", requirements_mapper,
        "Normalize confirmed criteria, constraints and prohibited actions into a typed requirement map.",
        output_artifact_kinds=("requirement_map",), supported_task_families=EVIDENCE_FAMILIES,
        composition_extension=True, requires_model=False, supports_parallel=True,
        tags=("preflight", "requirements", "deterministic")),
    "source_inventory": Cap("1.0", "transform", source_inventory,
        "Create a metadata-only inventory of supplied sources and extraction states.",
        output_artifact_kinds=("source_inventory",), supported_task_families=EVIDENCE_FAMILIES,
        composition_extension=True, requires_model=False, supports_parallel=True,
        tags=("preflight", "provenance", "deterministic")),
    "requirements_coverage_mapper": Cap("1.0", "transform", requirements_coverage_mapper,
        "Map explicit criteria to candidate verified findings using lexical overlap; never declares satisfaction.",
        output_artifact_kinds=("coverage_matrix",), supported_task_families=("research_report", "structured_document_analysis", "software_project_review"),
        required_input_artifact_kinds=("requirement_map", "validation"),
        composition_extension=True, requires_model=False, supports_parallel=True,
        tags=("coverage", "deterministic", "assurance-support")),
    "reasoning_worker": Cap("1.0", "agent", reasoning_worker,
        "Answer from reasoning alone when the user has chosen to continue without sources.",
        output_artifact_kinds=("reasoning",), supported_task_families=("reasoned_answer",), tags=("reasoning",)),
    "reasoning_renderer": Cap("1.0", "transform", reasoning_renderer,
        "Expose the reasoned answer as the deliverable.",
        output_artifact_kinds=("report",), supported_task_families=("reasoned_answer",),
        required_input_artifact_kinds=("reasoning",), requires_model=False, tags=("deliverable",)),
    "content_transformation_worker": Cap("1.0", "agent", content_transformation_worker,
        "Transform supplied content according to confirmed instructions using a structured, bounded output contract.",
        required_context=("usable_sources",), output_artifact_kinds=("transformation",),
        supported_task_families=("content_transformation",), tags=("transform", "preservation")),
    "transformation_fidelity_validator": Cap("1.0", "validator", transformation_fidelity_validator,
        "Independently check literal preservation of numbers, names, citations, caveat markers and must-preserve terms.",
        output_artifact_kinds=("transformation_fidelity",), supported_task_families=("content_transformation",),
        required_input_artifact_kinds=("transformation",), requires_model=False,
        tags=("fidelity", "deterministic", "assurance")),
    "transformation_renderer": Cap("1.0", "transform", transformation_renderer,
        "Expose the transformed content as the final task deliverable after fidelity checks.",
        output_artifact_kinds=("report",), supported_task_families=("content_transformation",),
        required_input_artifact_kinds=("transformation", "transformation_fidelity"), requires_model=False,
        tags=("deliverable", "transform")),
    "structured_data_profiler": Cap("1.0", "transform", structured_data_profiler,
        "Parse bounded CSV/TSV/JSON/JSONL and compute deterministic descriptive profiles with provenance.",
        required_context=("usable_structured_data",), output_artifact_kinds=("data_profile",),
        supported_task_families=("structured_data_analysis",), requires_model=False,
        tags=("data", "profiling", "deterministic")),
    "structured_data_narrative": Cap("1.0", "transform", structured_data_narrative,
        "Render a narrative only from deterministic descriptive profile values.",
        output_artifact_kinds=("report",), supported_task_families=("structured_data_analysis",),
        required_input_artifact_kinds=("data_profile",), requires_model=False,
        tags=("data", "report", "deterministic")),
    "structured_data_validator": Cap("1.0", "validator", structured_data_validator,
        "Verify dataset hash binding, profile shape and report grounding in deterministic profile outputs.",
        output_artifact_kinds=("data_validation",), supported_task_families=("structured_data_analysis",),
        required_input_artifact_kinds=("data_profile", "report"), requires_model=False,
        tags=("data", "provenance", "assurance")),
    "project_planner": Cap("1.0", "agent", project_planner,
        "Generate a typed project proposal under a deterministic PLAN_ONLY boundary.",
        output_artifact_kinds=("project_plan",), supported_task_families=("project_planning",),
        side_effect_level="NONE", tags=("project", "planning", "plan-only")),
    "project_plan_validator": Cap("1.0", "validator", project_plan_validator,
        "Validate project sections and milestone dependency integrity; enforce PLAN_ONLY.",
        output_artifact_kinds=("project_plan_validation",), supported_task_families=("project_planning",),
        required_input_artifact_kinds=("project_plan",), requires_model=False,
        tags=("project", "validation", "plan-only")),
    "project_plan_renderer": Cap("1.0", "transform", project_plan_renderer,
        "Render the validated proposal as a user-facing deliverable without executing it.",
        output_artifact_kinds=("report",), supported_task_families=("project_planning",),
        required_input_artifact_kinds=("project_plan", "project_plan_validation"), requires_model=False,
        tags=("project", "deliverable", "plan-only")),
}

REGISTRY = CapabilityRegistry(CAPS)


def capability_catalogue(family_id: str | None = None) -> list[dict]:
    return REGISTRY.catalogue(family_id)
