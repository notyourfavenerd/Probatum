from __future__ import annotations

from probatum.assurance.gates import gate_results
from probatum.contracts import Check
from probatum.verifiers.reconciliation import PairAssessments, reconcile_evidence


class PairModel:
    identity = "reconciliation.test/model"

    def __init__(self, assessments=None):
        self.assessments = assessments
        self.calls = 0

    def ask(self, system, user, schema):
        self.calls += 1
        assert schema is PairAssessments
        if self.assessments is not None:
            return PairAssessments(assessments=self.assessments)
        import ast, re
        match = re.search(r"PAIRS:\\n(.+)$", user, re.S)
        rows = ast.literal_eval(match.group(1)) if match else []
        return PairAssessments(assessments=[{
            "finding_a_id": row["finding_a_id"], "finding_b_id": row["finding_b_id"],
            "relation": "CONSISTENT", "severity": "MINOR", "rationale": "Claims are consistent."}
            for row in rows])


def findings():
    return [
        {"id": "F1", "claim": "Acme annual revenue in 2025 was 10 million dollars", "source_id": 1,
         "source_ref": "report-a.pdf#page=2", "quote": "Revenue was $10 million in 2025."},
        {"id": "F2", "claim": "Acme annual revenue in 2025 was 12 million dollars", "source_id": 2,
         "source_ref": "report-b.pdf#page=7", "quote": "Revenue was $12 million in 2025."},
    ]


def test_reconciliation_flags_material_conflict_without_selecting_winner():
    model = PairModel([{"finding_a_id": "F1", "finding_b_id": "F2", "relation": "CONTRADICTS",
                        "severity": "MATERIAL", "rationale": "The figures differ for the same stated period."}])
    result = reconcile_evidence(model, findings())
    assert result["status"] == "REVIEW_RECOMMENDED"
    assert result["candidate_pair_count"] == 1
    assert result["candidate_conflicts"][0]["finding_a_source"] == "report-a.pdf#page=2"
    assert "does not choose" in " ".join(result["limitations"])


def test_reconciliation_never_accepts_unrequested_pair_ids():
    model = PairModel([{"finding_a_id": "F1", "finding_b_id": "F999", "relation": "CONTRADICTS",
                        "severity": "MATERIAL", "rationale": "Unknown source finding."}])
    result = reconcile_evidence(model, findings())
    assert result["status"] == "UNKNOWN"
    assert result["assessed_pair_count"] == 0
    assert not result["candidate_conflicts"]


def test_incomplete_pair_assessment_is_unknown():
    data = findings() + [
        {"id": "F3", "claim": "Acme annual revenue in 2025 was 10 million dollars", "source_id": 3,
         "source_ref": "report-c.pdf#page=1", "quote": "Revenue was $10 million in 2025."}
    ]
    model = PairModel([{"finding_a_id": "F1", "finding_b_id": "F2", "relation": "CONSISTENT",
                        "severity": "MINOR", "rationale": "Consistent."}])
    result = reconcile_evidence(model, data)
    assert result["candidate_pair_count"] == 3
    assert result["assessed_pair_count"] == 1
    assert result["status"] == "UNKNOWN"


def test_no_comparable_pairs_does_not_invoke_model_and_limits_scope_claim():
    model = PairModel()
    data = [findings()[0], {"id": "F2", "claim": "A different subject has a unique characteristic", "source_id": 2,
                             "source_ref": "other.txt", "quote": "unique characteristic"}]
    result = reconcile_evidence(model, data)
    assert result["status"] == "NOT_APPLICABLE"
    assert model.calls == 0
    assert "does not prove" in result["limitations"][0]


def test_reversed_pair_order_is_accepted_once():
    model = PairModel([{"finding_a_id": "F2", "finding_b_id": "F1", "relation": "QUALIFIES",
                        "severity": "MINOR", "rationale": "One figure qualifies the other."}])
    result = reconcile_evidence(model, findings())
    assert result["status"] == "PASS"
    assert result["assessed_pair_count"] == 1


def test_not_applicable_reconciliation_does_not_fail_standard_gate():
    gates = gate_results(
        {"result": "PASS"},
        {"statements": [{"verdict": "SUPPORTED", "cites": ["F1"]}]},
        {"issues": []}, 1,
        {"status": "PASS"}, {"status": "PASS"}, {"status": "UNKNOWN"},
        {"status": "NOT_APPLICABLE"},
    )
    assert gates["evidence_reconciliation"] is Check.PASS
