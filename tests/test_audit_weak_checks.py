"""Regressions: truncated, duplicated and undetermined verdicts are not treated as passes."""
import pytest

from probatum.assurance import family
from probatum.evaluators.blind import BlindReview, blind_review
from probatum.evaluators.review import Review
from probatum.verifiers.evidence import Support, check_support
from tests.fakes import CLEAN, Evaluator, Producer
from tests.test_run import Base


class Blind:
    identity = "blind.example/m"

    def ask(self, system, user, schema):
        return BlindReview(status="PASS", findings=[])


def review(count, size):
    rows = [{"source_id": i, "ref": f"s{i}", "trust_class": "USER", "text": "x" * size} for i in range(count)]
    return blind_review(Blind(), "r", {"criteria": []}, "d", rows)


def test_blind_review_reports_source_and_excerpt_budgets():
    twelve = review(12, 6000)["not_reviewed"]
    assert any("8 of 12 sources" in item for item in twelve)
    assert any("characters of 6000 from s0" in item for item in twelve)
    thirteen = review(13, 10)["not_reviewed"]
    assert any("8 of 13 sources" in item for item in thirteen)
    assert "s0" in review(1, 6001)["not_reviewed"][0]


@pytest.mark.parametrize("order", [("NOT_SUPPORTED", "SUPPORTED"), ("SUPPORTED", "NOT_SUPPORTED")])
def test_conflicting_support_verdicts_take_the_worst(order):
    class Twice:
        identity = "e.example/m"

        def ask(self, system, user, schema):
            return Support(verdicts=[{"id": "S1", "verdict": v} for v in order])

    result = check_support(Twice(), "A costs $8 [F1].", {"F1": {"quote": "costs $8"}}, 1)
    assert result["statements"][0]["verdict"] == "NOT_SUPPORTED"


class RepairLosesAVerdict(Base):
    def test_pass_to_unknown_is_a_regression(self):
        class Forgetful(Evaluator):
            rounds = 0

            def ask(self, system, user, schema):
                result = super().ask(system, user, schema)
                if schema is Review:
                    self.rounds += 1
                    if self.rounds == 1:  # an issue forces a repair; claim support passes
                        return Review(criteria=result.criteria, issues=[{"severity": "BLOCKING", "issue": "fix"}])
                if schema is Support and self.rounds:
                    return Support(verdicts=[])
                return result

        self.start(Producer(report=CLEAN, repair=CLEAN), Forgetful())
        record = self.run_it()["A"]["assurance_record"]
        result = record["recovery"][0]["result"]
        self.assertIn("rejected: regression", result)
        self.assertIn("claim_support", result)
        self.assertEqual(record["round_used"], 1)


class DuplicateCriterion(Base):
    def test_research_path_takes_the_worst(self):
        class Twice(Evaluator):
            def ask(self, system, user, schema):
                result = super().ask(system, user, schema)
                if schema is Review:
                    rows = [c.model_dump() for c in result.criteria]
                    return Review(criteria=[{**c, "verdict": "NOT_MET"} for c in rows] + rows, issues=[])
                return result

        self.start(Producer(), Twice())
        self.assertNotEqual(self.run_it()["outcome"], "VERIFIED_COMPLETE")


def test_family_path_takes_the_worst_criterion():
    contract = mock_contract()
    review_ = family.FamilyReview(status="PASS", criteria=[
        {"criterion_id": "c1", "verdict": "NOT_MET"}, {"criterion_id": "c1", "verdict": "MET"}])
    assert family._criteria(contract, review_)[0]["c1"].value == "FAIL"


def mock_contract():
    from types import SimpleNamespace
    return SimpleNamespace(acceptance_criteria=[SimpleNamespace(id="c1", text="t", mandatory=True)])
