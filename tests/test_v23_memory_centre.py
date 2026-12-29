from pathlib import Path
import unittest

from probatum.api.schemas import MemoryUpdate

ROOT = Path(__file__).resolve().parents[1]


class MemoryCentreTests(unittest.TestCase):
    def test_disputed_is_an_explicit_memory_lifecycle_state(self):
        update = MemoryUpdate(status="DISPUTED")
        self.assertEqual(update.status, "DISPUTED")

    def test_memory_centre_exposes_user_controls_and_provenance(self):
        js = (ROOT / "probatum/api/static/app.js").read_text()
        for marker in (
            'function memoryPanel()', '"Correct"', '"Mark stale"', '"Mark disputed"',
            '"Revalidate"', '"Delete"', '"Filter by scope"',
            '"Provenance and verification"', 'content_sha256',
        ):
            self.assertIn(marker, js)

    def test_memory_delete_requires_confirmation(self):
        js = (ROOT / "probatum/api/static/app.js").read_text()
        self.assertIn('if (!confirm(`Permanently delete', js)


if __name__ == "__main__":
    unittest.main()
