"""Shared source-bounded extraction helper for registered task families."""
from probatum.agents.schemas import Findings
from probatum.capabilities.base import NodeHalt, Run
from probatum.kernel.retrieval import select_prompt_sources, select_relevant_excerpt

MAX_SOURCES = 8
MAX_CHARS_PER_SOURCE = 1800


def extract_evidence_findings(run: Run, system_prompt: str, extraction_mode: str) -> tuple[str, dict]:
    spec = run.rec["spec"]
    all_sources = run.store.sources(run.rec["task_id"], with_text=True)
    usable = [s for s in all_sources if s.get("extraction_status") in ("OK", "TRUNCATED", "OCR_COMPLETED") and s.get("text", "").strip()]
    if not usable:
        raise NodeHalt("no successfully extracted text source is available for this task family")
    query = run.task_context_text or " ".join(
        [str(spec.get("execution_brief") or spec.get("brief", ""))] +
        [str(x.get("text", x)) if isinstance(x, dict) else str(x)
         for x in spec.get("criteria", spec.get("requirements", [])) or []])
    # Rank every available source locally; only the most relevant are sent
    # to the model, avoiding token spend on early but unrelated uploads.
    selected, ranked, omitted = select_prompt_sources(query, usable, MAX_SOURCES)
    unread = [f"source {s['ref']} was not sent to the extraction model because it was not selected for the bounded model context after local relevance ranking"
              for s in omitted]
    excluded = []
    if run.rec.get("demo_fault") == "source_unavailable" and selected:
        excluded = [selected[0]["ref"]]
        selected = selected[1:]
    if not selected:
        raise NodeHalt("no usable source remains after source availability checks")
    body_parts = []
    for source in selected:
        text = source["text"]
        excerpt = select_relevant_excerpt(text, query, max_chars=MAX_CHARS_PER_SOURCE)
        if len(excerpt) < len(text):
            unread.append(f"only {len(excerpt)} characters of {len(text)} from {source['ref']} were sent as query-relevant excerpts; other source text was not reviewed")
        body_parts.append(
            f'<source id="{source["source_id"]}" ref="{source["ref"]}" kind="{source.get("kind", "unknown")}">\n'
            f'{excerpt}\n</source>'
        )
    out = run.ask(system_prompt, "\n\n".join(body_parts), Findings)
    return "findings", {
        **out.model_dump(), "extraction_mode": extraction_mode,
        "excluded": excluded, "unread": unread,
        "source_retrieval": [{"source_id": x.get("source_id"), "ref": x.get("ref"),
                              "score": x.get("score"), "matched_terms": x.get("matched_terms", [])}
                             for x in ranked[:MAX_SOURCES]],
    }
