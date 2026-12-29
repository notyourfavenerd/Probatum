import unittest
from pydantic import ValidationError
from probatum.contracts import Check, Criterion, IntentContract, Outcome
from probatum.kernel.disposition import decide
from probatum.kernel.state import IllegalTransition, Task


def contract(**kw):
    base = dict(task_id="t", original_request="compare tools", desired_outcome="a report",
                acceptance_criteria=(Criterion(id="a", text="5 tools"),
                                     Criterion(id="b", text="chart", mandatory=False)),
                intent_status="CONFIRMED", confirmed_by="test-user", confirmed_at="2026-01-01T00:00:00+00:00", confirmed_version=1)
    return IntentContract(**{**base, **kw})


P, F = Check.PASS, Check.FAIL
ALL = {"a": P, "b": P}


class Core(unittest.TestCase):
    def out(self, criteria=ALL, gates={"evidence": P}, **kw):
        return decide(contract(), criteria, gates, {"evidence"}, **kw)

    def test_statuses(self):
        self.assertEqual(self.out(), Outcome.VERIFIED_COMPLETE)
        self.assertEqual(self.out(gates={}), Outcome.REVIEW_REQUIRED)
        self.assertEqual(self.out({"b": P}), Outcome.REVIEW_REQUIRED)
        self.assertEqual(self.out({"a": F, "b": P}), Outcome.PARTIAL)
        self.assertEqual(self.out({"a": P, "b": F}), Outcome.COMPLETE_WITH_LIMITATIONS)
        self.assertEqual(self.out(limitations=("stale source",)), Outcome.COMPLETE_WITH_LIMITATIONS)
        self.assertEqual(self.out(deliverable=False), Outcome.FAILED)

    def test_unknown_blocks_confirmation(self):
        with self.assertRaises(ValidationError):
            contract(decision_critical_unknowns=("budget",))

    def test_no_skipping_to_running(self):
        with self.assertRaises(IllegalTransition):
            Task("t").move("RUNNING", "agent said so")

    def test_no_silent_early_finish(self):
        t = Task("t")
        with self.assertRaises(IllegalTransition):
            t.move("FINALIZED", "done")
        t.move("FINALIZED", "stop: cancelled by user")


if __name__ == "__main__":
    unittest.main()
