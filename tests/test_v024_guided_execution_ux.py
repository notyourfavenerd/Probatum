from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "probatum/api/static/app.js").read_text()
CSS = (ROOT / "probatum/api/static/style.css").read_text()


class GuidedExecutionUX(unittest.TestCase):
    def test_execution_guidance_uses_specific_plain_language_for_wait_states(self):
        self.assertIn('title = "Review this plan before Probatum starts"', APP)
        self.assertIn('title = "Probatum has safely paused at a checkpoint"', APP)
        self.assertIn('title = "Probatum needs one piece of information"', APP)
        self.assertIn('title = "Your completed work is safe"', APP)
        self.assertIn('title = "The result needs your attention"', APP)

    def test_execution_progress_hides_node_ids_and_technical_details_by_default(self):
        self.assertIn('section("Progress"', APP)
        self.assertIn('class: "execution-steps"', APP)
        self.assertIn('task-history-detail execution-diagnostics', APP)
        self.assertIn('"Technical execution details"', APP)
        self.assertIn('class: "step-diagnostic"', APP)

    def test_manual_pause_is_advanced_and_does_not_interview_the_user(self):
        self.assertIn('"More controls · pause and request a review"', APP)
        self.assertIn('"Pause at the next safe checkpoint"', APP)
        self.assertNotIn('prompt("What should the reviewer inspect at the next safe checkpoint?"', APP)

    def test_human_decisions_explain_their_consequence(self):
        self.assertIn('"Approve plan and start"', APP)
        self.assertIn('"Continue task"', APP)
        self.assertIn('"Stop this run"', APP)
        self.assertIn('"Inspect technical details"', APP)
        self.assertIn('row review-actions', APP)

    def test_guided_execution_layout_is_responsive(self):
        self.assertIn('.execution-steps {', CSS)
        self.assertIn('.review-card {', CSS)
        self.assertIn('@media (max-width: 560px)', CSS)


if __name__ == "__main__":
    unittest.main()
