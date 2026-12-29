"""Regression checks for the result-first, guided deliverable experience."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "probatum/api/static/app.js").read_text(encoding="utf-8")
CSS = (ROOT / "probatum/api/static/style.css").read_text(encoding="utf-8")


class GuidedResultsUX(unittest.TestCase):
    def test_completed_task_places_result_before_history_and_technical_context(self):
        draw = APP.split("function draw(t)", 1)[1].split("function tokenForm()", 1)[0]
        self.assertLess(draw.index("if (hasAssurance) main.append(result(t));"),
                        draw.index("main.append(taskJourney(t), taskNextStep(t))"))
        self.assertIn('taskHistoryDisclosure("Task journey"', draw)
        self.assertIn('const resultNeedsReview = t.outcome === "REVIEW_REQUIRED"', APP)

    def test_result_starts_with_plain_language_status_and_deliverable(self):
        for text in (
            'section("Your result"',
            'class: `result-status ${statusClass}`',
            'label: "Required checks passed"',
            'label: "Completed with limitations"',
            'label: "Partially complete"',
            'label: "Needs review"',
            'el("h3", null, hasDeliverable ? "The completed work" : "No deliverable was saved")',
        ):
            with self.subTest(text=text):
                self.assertIn(text, APP)

    def test_technical_counts_are_hidden_inside_quality_details(self):
        self.assertIn('el("summary", null, `Checks and requirements', APP)
        self.assertIn('class: "result-quality-summary"', APP)
        self.assertNotIn('class: "assurance-metrics"', APP)
        self.assertIn('Quality and supporting details', APP)

    def test_failure_reasons_are_explained_without_exposing_only_gate_ids(self):
        for gate, explanation in (
            ("claim_support", "Some claims may not be fully supported by their cited sources."),
            ("citations", "Some claims may not have complete source citations."),
            ("execution_audit", "The execution integrity check did not pass."),
        ):
            with self.subTest(gate=gate):
                self.assertIn(f'{gate}:', APP)
                self.assertIn(explanation, APP)
        self.assertIn('Important notes before you use this', APP)

    def test_users_can_download_or_copy_the_deliverable(self):
        self.assertIn('"Download result"', APP)
        self.assertIn('"Copy text"', APP)
        self.assertIn('navigator.clipboard.writeText(deliverable)', APP)
        self.assertIn('Use Download result instead.', APP)

    def test_missing_deliverables_are_not_rendered_as_fake_placeholder_documents(self):
        self.assertIn('const hasDeliverable = !!deliverable.trim();', APP)
        self.assertIn('There is no saved result to display or download.', APP)
        self.assertIn('hasDeliverable\n      ? el("div", { class: "deliverable-document" }', APP)

    def test_assurance_caveat_and_source_traceability_remain_available(self):
        self.assertIn('not a guarantee that every claim is true', APP)
        self.assertIn('Evidence and source reconciliation', APP)
        self.assertIn('Artifact identity and assurance provenance', APP)
        self.assertIn('inspect the source passages before relying on the affected claims', APP)

    def test_results_layout_is_responsive_and_has_dark_theme_support(self):
        for selector in (".result-status", ".result-attention", ".deliverable-heading",
                         ".result-actions", ".result-quality-summary"):
            with self.subTest(selector=selector):
                self.assertIn(selector, CSS)
        self.assertIn("@media (max-width: 600px)", CSS)
        self.assertIn("prefers-color-scheme: dark", CSS)


if __name__ == "__main__":
    unittest.main()
