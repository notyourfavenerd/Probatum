"""Optional structure-planning agent used for complex evidence-backed deliverables."""
from probatum.agents.schemas import Outline
from probatum.capabilities.base import NodeHalt, Run


OUTLINE = """Create a concise structure for the user's requested deliverable. Use only the verified FINDINGS
listed below as factual support. Map every section to relevant acceptance criterion IDs and finding IDs.
Do not introduce new factual assertions, sources, recommendations, or requirements. Do not omit a criterion
that can be addressed from the findings; when evidence is missing, make that limitation visible in a section.
Return a useful outline, not the final report."""


def outline_planner(run: Run) -> tuple[str, dict]:
    findings = run.input("validation")["verified"]
    if not findings:
        raise NodeHalt("cannot outline a deliverable without verified findings")
    rows = "\n".join(f'{f["id"]}: {f["claim"]}' for f in findings)
    out = run.ask(OUTLINE, "VERIFIED FINDINGS:\n" + rows, Outline)
    known_criteria = {c["id"] for c in run.rec["spec"].get("criteria", [])}
    known_findings = {f["id"] for f in findings}
    covered_criteria: set[str] = set()
    for section in out.sections:
        unknown_criteria = set(section.criterion_ids) - known_criteria
        unknown_findings = set(section.finding_ids) - known_findings
        if unknown_criteria or unknown_findings:
            raise NodeHalt(f"outline references unknown IDs: criteria={sorted(unknown_criteria)}, findings={sorted(unknown_findings)}")
        covered_criteria.update(section.criterion_ids)
    missing_criteria = known_criteria - covered_criteria
    if missing_criteria:
        raise NodeHalt(f"outline does not map every acceptance criterion: {sorted(missing_criteria)}")
    return "outline", out.model_dump()
