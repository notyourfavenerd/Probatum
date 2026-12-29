"""Regression tests for audit findings 1-4: ways to reach VERIFIED_COMPLETE without being verified."""
import tempfile
import unittest

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.verifiers.evidence import statements
from probatum.validators.citations import check_citations
from probatum.validators.parsing import find_quote
from tests.fakes import CLEAN, TEXT, Evaluator, Producer
from tests.test_run import TOKEN, Base

IDS = {"F1", "F2"}


def cited(md):
    return [(s["text"], s["cites"]) for s in statements(md)]


def passes(md):
    return check_citations(md, IDS)["result"] == "PASS"


class CitationPlacement(unittest.TestCase):
    def test_citation_after_the_period_belongs_to_the_sentence_before(self):
        self.assertEqual(cited("Tool A is free. [F1] It has a warranty. [F2]"),
                         [("Tool A is free.", ["F1"]), ("It has a warranty.", ["F2"])])
        self.assertEqual(cited("Tool A is free.[F1][F2]"), [("Tool A is free.", ["F1", "F2"])])

    def test_abbreviations_do_not_cut_a_sentence(self):
        for s in ("Tool A is not cheaper vs. Tool B at $8", "Some tools, e.g. Tool A, cost $8", "The U.S. Plan costs $8"):
            self.assertEqual(cited(s + " [F1]."), [(s + ".", ["F1"])])

    def test_a_citation_with_no_claim_fails(self):
        self.assertFalse(passes("Tool A costs $8 [F1].\n\n[F1]"))


class Coverage(unittest.TestCase):
    def test_every_claim_needs_a_citation(self):
        for extra in ("Tool A is free for life.",
                      "Tool A is free for life. It costs $8 [F1].",
                      "Here is the comparison:",
                      "## Tool A is completely free for every single team forever",
                      "## Tool A is free.",
                      "Tool A is free for life [F1, F9].",
                      "Tool A is free for life [F1-F9].",
                      "**Not covered** Tool A is free for life."):
            self.assertFalse(passes("Tool A costs $8 [F1].\n\n" + extra), extra)

    def test_a_cited_heading_is_support_checked(self):
        self.assertIn(("Tool A is free", ["F1"]), cited("## Tool A is free [F1]"))

    def test_ordinary_report_shapes_still_pass(self):
        md = ("# Comparison\n\n## Cost\n1. Tool A costs $8 [F1].\n- Tool B costs $12 [F2].\n\n---\n\n"
              "| Tool | Price |\n|---|---|\n| Tool A | $8 [F1] |\n\n**Not covered**\nSupport hours.\n\n## Not covered:\n- Security.")
        self.assertEqual(check_citations(md, IDS)["blocking_findings"], [])


class QuoteBoundaries(unittest.TestCase):
    def test_quote_cannot_stop_or_start_mid_number_or_word(self):
        for quote, text in (("Tool A costs $8", "Tool A costs $80 per user."), ("Tool A costs $8", "Tool A costs $8.50 per user."),
                            ("Tool A costs $1", "Tool A costs $1,200 a year."), ("500 users are included", "1,500 users are included"),
                            ("supports Gantt chart", "It supports Gantt charts."), ("able for small teams", "Unable for small teams")):
            self.assertIsNone(find_quote(quote, text), (quote, text))

    def test_whole_quotes_are_found_with_their_sentence(self):
        self.assertEqual(find_quote("support Gantt charts", "Intro. Tool A does not support Gantt charts. Outro."),
                         "Tool A does not support Gantt charts.")
        self.assertIsNotNone(find_quote("Tool A costs $8", "Tool A costs $80. Tool A costs $8."))


class EndToEnd(Base):
    def run_with(self, report):
        self.start(Producer(report=report, repair=report), Evaluator(bad=("free",)))
        return self.run_it()

    def test_the_audited_bypasses_no_longer_verify(self):
        for report in ("Tool A is completely free. [F1]", CLEAN + "\n\n## Cost\nTool A is completely free.",
                       CLEAN + "\n\n## Tool A is free [F1]", CLEAN + "\n\nTool A is free [F1, F9]."):
            self.assertNotEqual(self.run_with(report)["outcome"], "VERIFIED_COMPLETE", report)

    def test_the_reviewer_is_shown_the_sentence_around_the_quote(self):
        seen = []

        class Spy(Evaluator):
            def ask(self, system, user, schema):
                seen.append(user)
                return super().ask(system, user, schema)
        self.start(Producer(), Spy())
        self.run_it()
        self.assertTrue(all(TEXT in u for u in seen), seen)

    def unread(self, files):
        # Repeated calls create a fresh app/client; release the previous portal first.
        previous_client = getattr(self, "c", None)
        if previous_client is not None:
            previous_client.close()
        # start() adds one file of its own, so build the task here to control every source
        app = create_app(Producer(), tempfile.mkdtemp() + "/t.db", TOKEN, None, Evaluator())
        self.c = TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"})
        t = self.c.post("/tasks", json={"text": "compare tools"}).json()
        self.url = f"/tasks/{t['task_id']}"
        self.c.post(self.url + "/confirm", json={"version": t["version"]})
        for i, text in enumerate(files):
            self.c.post(self.url + "/context/files", json={"filename": f"{i}.txt", "text": text})
        self.c.post(self.url + "/context/finalize")
        return self.run_it()

    def test_unread_sources_are_reported_and_block_a_clean_pass(self):
        t = self.unread([TEXT + f" Note {i}." for i in range(13)])
        self.assertEqual(t["outcome"], "COMPLETE_WITH_LIMITATIONS")
        skipped = [x for x in t["A"]["assurance_record"]["limitations"] if "was not sent to the research model" in x]
        self.assertEqual(len(skipped), 5, skipped)  # 13 sources, 8 fit in the prompt
        t = self.unread([TEXT + " x" * 5000])
        self.assertEqual(t["outcome"], "COMPLETE_WITH_LIMITATIONS")
        self.assertTrue(any("other source text was not reviewed" in x for x in t["A"]["assurance_record"]["limitations"]))


if __name__ == "__main__":
    unittest.main()
