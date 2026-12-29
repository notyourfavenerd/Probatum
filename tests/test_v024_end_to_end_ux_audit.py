"""Regression checks for the end-to-end guided UX audit improvements."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "probatum/api/static/app.js").read_text(encoding="utf-8")


class EndToEndUXAudit(unittest.TestCase):
    def test_task_refresh_retries_transient_network_and_server_failures(self):
        self.assertIn("let loadRetryCount = 0;", APP)
        self.assertIn("Connection interrupted. Your saved task is safe; Probatum is trying to reconnect.", APP)
        self.assertIn("Math.min(30000, 2000 * (2 ** (loadRetryCount - 1)))", APP)
        self.assertIn('if (r.status === 0 || r.status >= 500)', APP)

    def test_primary_task_actions_are_guarded_against_double_submission(self):
        self.assertIn("let actionInFlight = false;", APP)
        self.assertIn("if (actionInFlight) return;", APP)
        self.assertIn('submit.textContent = "Creating your task…"', APP)

    def test_sign_in_has_validation_busy_state_and_network_feedback(self):
        self.assertIn('type: "email", id: "account-email"', APP)
        self.assertIn('if (!email.trim() || !password)', APP)
        self.assertIn('button.disabled = true', APP)
        self.assertIn("Probatum could not be reached. Check your connection and try again.", APP)

    def test_development_token_is_not_in_the_primary_sign_in_path(self):
        self.assertIn('class: "task-history-detail development-access"', APP)
        self.assertIn('el("summary", null, "Development access (optional)")', APP)

    def test_task_history_search_is_debounced_and_stale_responses_are_ignored(self):
        self.assertIn("let refreshSequence = 0, searchTimer = null;", APP)
        self.assertIn("setTimeout(refresh, 250)", APP)
        self.assertIn("sequence !== refreshSequence", APP)


if __name__ == "__main__":
    unittest.main()
