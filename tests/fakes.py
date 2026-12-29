import re

from probatum.evaluators.review import Review
from probatum.verifiers.evidence import Support
from probatum.verifiers.reconciliation import PairAssessments
from probatum.kernel.llm import ModelError
from probatum.agents.schemas import Findings, Report, Outline

TEXT = "Tool A costs $8 per user per month and supports Gantt charts."
GOOD = {"claim": "Tool A costs $8 per user per month", "source_id": 1, "quote": "costs $8 per user per month"}
FAKE = {"claim": "Tool A is free", "source_id": 1, "quote": "Tool A is completely free forever"}
CLEAN = "## Cost\nTool A costs $8 per user per month [F1].\n\n## Not covered\nOther tools."


class Producer:
    identity = "producer.example/m"

    def __init__(self, findings=(GOOD,), report=CLEAN, repair=CLEAN, fail_write_once=False):
        self.findings, self.report, self.repair, self.fail = list(findings), report, repair, fail_write_once
        self.calls = []

    def ask(self, system, user, schema):
        self.calls.append(schema.__name__ + (":repair" if system.startswith("REPAIR") else ""))
        if schema.__name__ == "Draft":
            return schema.model_validate({"desired_outcome": "compare", "acceptance_criteria": ["costs"]})
        if schema is Findings:
            return Findings(findings=self.findings)
        if schema is Outline:
            criteria = re.findall(r"- (c\d+):", system + "\n" + user)
            findings = re.findall(r"^(F\d+):", user, re.M)
            return Outline.model_validate({"title": "Evidence-backed comparison", "sections": [
                {"heading": "Findings", "purpose": "Compare the evidence relevant to the user's requirements.",
                 "criterion_ids": criteria, "finding_ids": findings},
                {"heading": "Limitations", "purpose": "Identify areas not established by the supplied evidence.",
                 "criterion_ids": criteria, "finding_ids": findings},
            ]})
        if self.fail and not system.startswith("REPAIR"):
            self.fail = False
            raise ModelError("HTTP 429")
        return Report(markdown=self.repair if system.startswith("REPAIR") else self.report)


class Evaluator:
    """Marks statements containing a word in `bad` as unsupported."""
    def __init__(self, bad=("lifetime",), blocking=(), criterion="MET", identity="evaluator.example/m", fail_once=False):
        self.bad, self.blocking, self.criterion, self.identity, self.fail = bad, blocking, criterion, identity, fail_once
        self.calls = []

    def ask(self, system, user, schema):
        self.calls.append(schema.__name__)
        if self.fail and schema is Review:  # outage strikes after the support check has finished
            self.fail = False
            raise ModelError("HTTP 429")
        if schema is Support:
            rows = re.findall(r"^(S\d+): (.*)$", user, re.M)
            return Support(verdicts=[{"id": i, "verdict": "NOT_SUPPORTED" if any(b in t for b in self.bad) else "SUPPORTED"} for i, t in rows])
        if schema is Review:
            return Review(criteria=[{"id": i, "verdict": self.criterion} for i in re.findall(r"^- (c\d+):", user, re.M)],
                          issues=[{"severity": "BLOCKING", "issue": b} for b in self.blocking if b in user])
        if schema is PairAssessments:
            # The default test evaluator finds no contradiction unless a test
            # explicitly injects a pair assessment with a dedicated fake.
            payload = re.search(r"PAIRS_JSON:\n(.+)$", user, re.S)
            import json
            try:
                pairs = json.loads(payload.group(1)) if payload else []
            except Exception:
                pairs = []
            return PairAssessments(assessments=[{
                "finding_a_id": row["finding_a_id"], "finding_b_id": row["finding_b_id"],
                "relation": "CONSISTENT", "severity": "MINOR", "rationale": "No contradiction in the supplied extracts."}
                for row in pairs])
        raise AssertionError(schema)
