"""Task-family registry.

Task families describe supported *shapes of work*. They do not import user
code, grant tools, or make policy decisions. Each family selects a reviewed,
registered workflow graph and an assurance path appropriate to its artifact type.
"""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re


@dataclass(frozen=True)
class TaskFamily:
    family_id: str
    version: str
    name: str
    description: str
    extractor_capability: str
    default_assurance_profile: str
    deliverable_kind: str
    supported_inputs: tuple[str, ...]
    limitations: tuple[str, ...]
    # Context-facing capability input contract. Kept in the kernel layer so
    # context planning does not depend on orchestration/runtime registries.
    capability_version: str = "1.0"
    capability_kind: str = "AGENT"
    required_context: tuple[str, ...] = ()
    tool_scopes: tuple[str, ...] = ()
    risk_class: str = "LOW"
    side_effect_level: str = "NONE"
    required_input_artifact_kinds: tuple[str, ...] = ()
    optional_input_artifact_kinds: tuple[str, ...] = ()

    def capability_contract(self) -> dict:
        return {"capability_id": self.extractor_capability, "version": self.capability_version,
                "kind": self.capability_kind, "required_context": list(self.required_context),
                "required_input_artifact_kinds": list(self.required_input_artifact_kinds),
                "optional_input_artifact_kinds": list(self.optional_input_artifact_kinds),
                "tool_scopes": list(self.tool_scopes), "risk_class": self.risk_class,
                "side_effect_level": self.side_effect_level, "schema_version": "1.0"}

    def public_manifest(self) -> dict:
        return {
            "family_id": self.family_id,
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "extractor_capability": self.extractor_capability,
            "default_assurance_profile": self.default_assurance_profile,
            "deliverable_kind": self.deliverable_kind,
            "supported_inputs": list(self.supported_inputs),
            "limitations": list(self.limitations),
        }


TASK_FAMILIES: dict[str, TaskFamily] = {
    "research_report": TaskFamily(
        "research_report", "1.0", "Evidence-backed research",
        "Research, compare, explain or synthesize information from supplied or authorized sources.",
        "research_worker", "STANDARD", "research_report",
        ("text", "markdown", "csv", "json", "yaml", "pdf_pages", "web_snapshots"),
        ("Web results are source snapshots and may be snippets; external actions are not performed.",),
        required_context=("usable_sources",), tool_scopes=("files:read", "web_search:read"),
    ),
    "structured_document_analysis": TaskFamily(
        "structured_document_analysis", "1.0", "Structured document analysis",
        "Extract, summarize, compare or analyze user-provided documents while grounding findings in exact source passages.",
        "document_analysis_worker", "STANDARD", "document_analysis_report",
        ("text", "markdown", "csv", "json", "yaml", "pdf_pages"),
        ("Only successfully extracted text is analyzed; image-only PDF pages remain OCR_REQUIRED.",
         "The analysis is not legal, medical, financial or other regulated professional advice."),
        required_context=("usable_documents",), tool_scopes=("files:read",),
    ),
    "software_project_review": TaskFamily(
        "software_project_review", "1.0", "Software project review",
        "Review supplied source files for evidence-backed defects, maintainability concerns, design risks and test gaps.",
        "software_project_review_worker", "STANDARD", "software_project_review_report",
        ("python", "javascript", "typescript", "tsx", "jsx", "sql", "shell", "yaml", "toml", "json", "markdown"),
        ("This is static review of supplied text only; Probatum does not execute uploaded code.",
         "Findings are limited to supplied files and cannot establish runtime behavior without execution evidence."),
        required_context=("usable_code_sources",), tool_scopes=("files:read",), risk_class="MEDIUM",
    ),
    "content_transformation": TaskFamily(
        "content_transformation", "1.0", "Content transformation",
        "Rewrite, restructure, simplify, adapt style, format, condense, expand or convert supplied content while checking fidelity.",
        "content_transformation_worker", "STANDARD", "transformed_content",
        ("text", "markdown", "pdf_pages", "html", "csv", "json", "yaml"),
        ("Meaning equivalence requires semantic review; literal preservation checks cannot prove full fidelity.",),
        required_context=("usable_sources",),
    ),
    "structured_data_analysis": TaskFamily(
        "structured_data_analysis", "1.0", "Structured data analysis",
        "Profile tabular CSV, TSV, JSON and JSONL data using bounded deterministic descriptive statistics.",
        "structured_data_profiler", "STANDARD", "structured_data_report",
        ("csv", "tsv", "json", "jsonl"),
        ("Descriptive profiling only; forecasting, causal inference and inferential statistics are not performed.",),
        capability_kind="TRANSFORM", required_context=("usable_structured_data",),
    ),
    "project_planning": TaskFamily(
        "project_planning", "1.0", "Project planning",
        "Prepare a structured project proposal with objectives, scope, milestones, dependencies, risks, assumptions and acceptance criteria.",
        "project_planner", "STANDARD", "project_proposal",
        ("text", "markdown", "pdf_pages", "json", "yaml"),
        ("PLAN_ONLY: Probatum proposes a plan and does not execute project actions or external writes.",),
        required_context=(), side_effect_level="NONE",
    ),
    "reasoned_answer": TaskFamily(
        "reasoned_answer", "1.0", "Reasoned answer",
        "Answer from model reasoning alone, when the user chooses to continue without sources.",
        "reasoning_worker", "STANDARD", "reasoned_answer", ("text",),
        ("No sources were used; facts are not verified. A review checks only how well the answer fits the request.",),
        required_context=(),
    ),
}

CODE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".sql", ".sh", ".yaml", ".yml", ".toml"}
DOCUMENT_SUFFIXES = {".pdf", ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".xml", ".html", ".docx", ".pptx", ".xlsx"}
DATA_SUFFIXES = {".csv", ".tsv", ".json", ".jsonl", ".xlsx"}
CODE_TERMS = (
    "code review", "review the code", "review this code", "review my code", "review the codebase",
    "audit the codebase", "software project", "find bugs", "identify bugs", "debug this project",
    "static analysis", "code quality", "repository review", "repo review", "source code",
)
DOCUMENT_TERMS = (
    "analyze this document", "analyse this document", "analyze these documents", "analyse these documents",
    "document analysis", "summarize this document", "summarise this document", "extract from this document",
    "compare these documents", "review the uploaded document", "analyze the uploaded file",
)
TRANSFORM_TERMS = (
    "rewrite", "rephrase", "paraphrase", "restructure", "simplify", "make this simpler", "make it simpler", "make this more professional", "make it more professional",
    "make this more formal", "make it more formal", "change the tone", "change its tone",
    "adapt the style", "format this", "reformat", "condense", "expand this",
    "convert this", "transform this", "turn this into", "make this more concise", "make it more concise",
)
DATA_TERMS = (
    "structured data", "data analysis", "analyze the data", "analyse the data", "analyze this dataset",
    "analyse this dataset", "profile this dataset", "dataset profile", "analyze this csv", "analyse this csv",
    "analyze this tsv", "analyze this jsonl", "summarize the dataset", "summarise the dataset",
    "descriptive statistics", "data profiling", "spreadsheet data",
)
PLANNING_TERMS = (
    "project plan", "project planning", "plan this project", "plan the project", "create a project plan",
    "prepare a project proposal", "project proposal", "implementation roadmap", "project milestones",
    "delivery plan", "execution roadmap", "project scope and milestones",
)


def _source_ref(source: dict) -> str:
    return str(source.get("ref") or source.get("filename") or "").lower()


def classify_task(task_spec: dict, sources: list[dict] | None = None) -> dict:
    """Deterministically classify one of the six supported task families.

    Explicit family intent takes precedence over weak extension signals. Ambiguous
    generic requests remain research tasks rather than being guessed from a file suffix.
    """
    brief = " ".join([
        str(task_spec.get("brief", "")),
        str(task_spec.get("execution_brief", "")),
        str(task_spec.get("original_request", "")),
    ]).lower()
    refs = [_source_ref(s) for s in (sources or [])]
    suffixes = [PurePosixPath(r.split("#", 1)[0]).suffix for r in refs]
    code_sources = [r for r, suffix in zip(refs, suffixes) if suffix in CODE_SUFFIXES]
    data_sources = [r for r, suffix in zip(refs, suffixes) if suffix in DATA_SUFFIXES]
    document_sources = [r for r, suffix in zip(refs, suffixes) if suffix in DOCUMENT_SUFFIXES]

    code_hits = [term for term in CODE_TERMS if term in brief]
    data_hits = [term for term in DATA_TERMS if term in brief]
    planning_hits = [term for term in PLANNING_TERMS if term in brief]
    transform_hits = [term for term in TRANSFORM_TERMS if term in brief]
    document_hits = [term for term in DOCUMENT_TERMS if term in brief]

    # Strongly specific task intents outrank file extensions. This avoids treating
    # a CSV being rewritten as a request for descriptive data analysis.
    has_code_review_verb = any(term in brief for term in ("review", "audit", "debug", "inspect", "find", "check", "analyze", "analyse"))
    if (code_hits or (code_sources and has_code_review_verb)) and (
        code_sources or any(term in brief for term in ("source code", "codebase", "repository review", "repo review"))
    ):
        return {"family_id": "software_project_review", "confidence": 0.94 if code_sources else 0.78,
                "reason": "software-review intent detected" + (f" with {len(code_sources)} code-like source(s)" if code_sources else "; source files still need to be supplied"),
                "signals": code_hits[:5], "source_refs": code_sources}

    if data_hits or (data_sources and any(x in brief for x in ("analyze", "analyse", "profile", "describe", "summarize", "summarise"))):
        return {"family_id": "structured_data_analysis", "confidence": 0.95 if data_sources else 0.84,
                "reason": "structured-data analysis intent detected" + (f" with {len(data_sources)} data source(s)" if data_sources else "; compatible dataset input is required"),
                "signals": data_hits[:5] or ["structured data source plus analysis verb"], "source_refs": data_sources}

    if planning_hits:
        return {"family_id": "project_planning", "confidence": 0.95,
                "reason": "explicit project-planning intent detected", "signals": planning_hits[:5], "source_refs": refs}

    if transform_hits:
        return {"family_id": "content_transformation", "confidence": 0.94,
                "reason": "explicit content-transformation intent detected", "signals": transform_hits[:5], "source_refs": document_sources or refs}

    has_document_object = any(term in brief for term in ("document", "documents", "uploaded file", "uploaded files", "pdf", "notes", "report"))
    has_analysis_verb = any(term in brief for term in ("summarize", "summarise", "analyze", "analyse", "extract", "compare", "review"))
    has_pdf_pages = any("#page=" in ref or ref.endswith(".pdf") for ref in refs)
    if document_hits or ((has_pdf_pages or (document_sources and has_document_object)) and has_analysis_verb):
        return {"family_id": "structured_document_analysis", "confidence": 0.93 if document_sources else 0.78,
                "reason": "document-analysis intent detected" + (f" with {len(document_sources)} document-like source(s)" if document_sources else ""),
                "signals": document_hits[:5] or ["document-like sources plus analysis verb"], "source_refs": document_sources}

    return {"family_id": "research_report", "confidence": 0.72,
            "reason": "no explicit specialized-family pattern; use the source-grounded research family",
            "signals": [], "source_refs": refs}


def catalogue() -> list[dict]:
    return [TASK_FAMILIES[key].public_manifest() for key in sorted(TASK_FAMILIES)]
