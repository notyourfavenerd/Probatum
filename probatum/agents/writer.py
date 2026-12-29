"""Report writer: write only from verified findings, citing each one."""
from probatum.agents.schemas import Report
import json
from probatum.capabilities.base import NodeHalt, Run

def json_outline(outline: dict) -> str:
    return "\n".join(f"- {s['heading']}: {s['purpose']} [criteria={','.join(s.get('criterion_ids', []))}; findings={','.join(s.get('finding_ids', []))}]"
                     for s in outline.get("sections", []))


SEEDED_SENTENCE = "Tool A also offers a free lifetime plan for nonprofits"  # the demo fault; see the assurance record

WRITE = """Write the deliverable in Markdown using ONLY the numbered FINDINGS. Every sentence, bullet and table
row must cite its finding id like [F2], one id per pair of brackets. Do not write introductions, summaries or
other sentences without a citation. Keep headings short. Do not state anything the findings do not support. End with
a short section headed '## Not covered' listing what the findings do not address. Do not invent budget, team size or preferences."""


def report_writer(run: Run) -> tuple[str, dict]:
    spec, v = run.rec["spec"], run.input("validation")["verified"]
    facts = "\n".join(f'{f["id"]}: {f["claim"]} (source: {f["source_ref"]})' for f in v)
    outline = run.input_optional("outline")
    structure = ""
    if outline:
        structure = "\n\nAPPROVED STRUCTURE (headings and section purposes only; do not treat as evidence):\n" + json_outline(outline)
    inventory = run.input_optional("source_inventory")
    coverage = run.input_optional("coverage_matrix")
    # The shared task context already carries confirmed criteria and guardrails. Do not
    # serialize the full requirement map again; pass only lexical finding IDs.
    source_context = ""
    if inventory:
        source_context = "\n\nSOURCE INVENTORY (metadata and extraction limitations only; not evidence):\n" + json.dumps({
            "total_sources": inventory.get("total_sources"),
            "by_extraction_status": inventory.get("by_extraction_status"),
            "limitations": inventory.get("limitations"),
        }, ensure_ascii=False)
    coverage_context = ""
    if coverage:
        compact_coverage = {
            "criteria": [{"id": row.get("criterion_id"),
                          "candidate_finding_ids": [item.get("finding_id") for item in row.get("candidate_findings", [])],
                          "lexical_status": row.get("lexical_status")}
                         for row in coverage.get("criteria", [])],
            "semantic_verification": coverage.get("semantic_verification", "NOT_PERFORMED"),
        }
        coverage_context = "\n\nLEXICAL COVERAGE HINTS (not proof):\n" + json.dumps(compact_coverage, ensure_ascii=False)
    out = run.ask(WRITE, "FINDINGS:\n" + facts + structure + source_context + coverage_context, Report)
    md = out.markdown
    if run.rec.get("demo_fault") == "unsupported_claim":  # seeded for the demo; disclosed in the assurance record
        md += f"\n\n{SEEDED_SENTENCE} [F1]."
    return "report", {"markdown": md}
