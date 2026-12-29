from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ContextExperienceTests(unittest.TestCase):
    def test_source_review_exposes_extraction_and_freshness(self):
        js = (ROOT / "probatum/api/static/app.js").read_text()
        self.assertIn("function sourceFreshness(source)", js)
        self.assertIn("function extractionGuidance(status)", js)
        for status in ("OK", "TRUNCATED", "OCR_REQUIRED", "OCR_FAILED", "OCR_COMPLETED", "QUARANTINED", "SNIPPET_ONLY", "REVOKED"):
            self.assertIn(status + ":", js)

    def test_context_review_exposes_requirement_gaps_and_limitations(self):
        js = (ROOT / "probatum/api/static/app.js").read_text()
        self.assertIn("function manifest(t)", js)
        self.assertIn("missing_mandatory_context_requirements", js)
        self.assertIn("requirement_mappings", js)
        self.assertIn("does not establish that source claims are true", js)

    def test_context_preparation_uses_guided_choices_and_project_discovery(self):
        js = (ROOT / "probatum/api/static/app.js").read_text()
        self.assertIn('function contextForm(t)', js)
        self.assertIn('api("/projects")', js)
        self.assertIn('Let Probatum research', js)
        self.assertIn('Use a saved project', js)
        self.assertIn('Continue without extra documents', js)
        self.assertNotIn('Exact project reference (e.g.', js)
        self.assertIn('Technical context assessment', js)

    def test_guided_context_api_and_store_are_available(self):
        api = (ROOT / "probatum/api/app.py").read_text()
        store = (ROOT / "probatum/kernel/store.py").read_text()
        self.assertIn('@r.get("/projects")', api)
        self.assertIn('def list_project_libraries(self, user_id: str)', store)

    def test_source_review_styles_are_responsive_safe(self):
        css = (ROOT / "probatum/api/static/style.css").read_text()
        self.assertIn(".source-review-list", css)
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn("flex-wrap: wrap", css)


if __name__ == "__main__":
    unittest.main()
