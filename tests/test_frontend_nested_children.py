"""Regression test for nested DOM child arrays in the task intent review."""
from pathlib import Path
import shutil
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser dependency
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "probatum" / "api" / "static" / "app.js"


@unittest.skipUnless(sync_playwright and (shutil.which("chromium") or Path("/usr/bin/chromium").exists()),
                     "Playwright and Chromium are required for frontend DOM regression")
class NestedIntentChildrenRegression(unittest.TestCase):
    def test_intent_review_renders_nested_sections_as_dom_not_object_strings(self):
        executable = shutil.which("chromium") or "/usr/bin/chromium"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=executable, args=["--no-sandbox"]
            )
            try:
                page = browser.new_page()
                page.set_content('<!doctype html><html><body><main id="main"></main><p id="msg"></p></body></html>')
                page.add_script_tag(content="window.__storage = {getItem: () => null, setItem: () => {}, removeItem: () => {}};")
                source = APP_JS.read_text(encoding="utf-8").replace("sessionStorage", "window.__storage")
                page.add_script_tag(content=source)
                page.evaluate("""() => {
                  const fixture = {
                    task_id: 'nested-array-fixture', state: 'INTENT_DRAFTED', answers: [], version: 1,
                    contract: {
                      version: 1, intent_status: 'DRAFT', desired_outcome: 'Compare subscription options',
                      acceptance_criteria: [
                        {text: 'Calculate costs for the five-person team'},
                        {text: 'Compare the included features'}
                      ],
                      permitted_assumptions: ['Use monthly billing unless annual pricing is requested'],
                      must_preserve: ['Use the supplied source for pricing details'],
                      prohibited_actions: ['Do not infer unavailable discounts'],
                      required_deliverables: ['A comparison table'],
                      verification_expectations: ['Show the source for each price'],
                      constraints: {team_size: 5}, required_approvals: ['User confirms final recommendation'],
                      authorized_tools: ['Document reader'], decision_critical_unknowns: [], clarification_answers: []
                    }
                  };
                  const rendered = intent(fixture);
                  rendered.id = 'intent-render-regression';
                  document.querySelector('#main').append(rendered);
                }""")
                text = page.locator("#intent-render-regression").inner_text()
                self.assertIn("Must keep:", text)
                self.assertIn("Use the supplied source for pricing details", text)
                self.assertIn("Must not:", text)
                self.assertIn("Do not infer unavailable discounts", text)
                self.assertIn("Deliverables:", text)
                self.assertIn("A comparison table", text)
                self.assertIn("Checks expected:", text)
                self.assertIn("Show the source for each price", text)
                self.assertIn("Constraints:", text)
                self.assertIn("team_size: 5", text)
                self.assertNotIn("[object HTMLParagraphElement]", text)
                self.assertNotIn("[object HTMLUListElement]", text)
                self.assertNotIn("[object Object]", text)
            finally:
                browser.close()

    def test_saved_task_can_be_left_for_a_clean_new_task_form(self):
        executable = shutil.which("chromium") or "/usr/bin/chromium"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True, executable_path=executable, args=["--no-sandbox"]
            )
            try:
                page = browser.new_page()
                page.set_content('<!doctype html><html><body><main id="main"></main><p id="msg"></p></body></html>')
                page.add_script_tag(content="window.__storage = {getItem: () => null, setItem: () => {}, removeItem: () => {}};")
                source = APP_JS.read_text(encoding="utf-8").replace("sessionStorage", "window.__storage")
                page.add_script_tag(content=source)
                page.evaluate("""() => {
                  window.fetch = async () => ({ok:true, status:200, json:async()=>({items:[]})});
                  token = 'test-token';
                  taskId = 'saved-sample-task';
                  window.__storage.setItem('probatum_task', taskId);
                  const task = {
                    task_id: taskId, state: 'INTENT_DRAFTED', original_request: 'Compare software subscriptions',
                    answers: [], artifacts: [], sources: [], reviews: [], version: 1,
                    contract: {
                      version: 1, intent_status: 'DRAFT', desired_outcome: 'Compare subscription options',
                      acceptance_criteria: [{text:'Calculate costs for a five-person team'}],
                      permitted_assumptions: [], must_preserve: [], prohibited_actions: [],
                      required_deliverables: [], verification_expectations: [], constraints: {},
                      required_approvals: [], authorized_tools: [], decision_critical_unknowns: [], clarification_answers: []
                    }
                  };
                  draw(task);
                }""")
                self.assertIn("Calculate costs for a five-person team", page.locator("#main").inner_text())
                page.get_by_role("button", name="Start a new task").click()
                page.locator(".start-form").wait_for()
                self.assertEqual(page.locator("#req").input_value(), "")
                self.assertNotIn("Calculate costs for a five-person team", page.locator("#main").inner_text())
                self.assertIsNone(page.evaluate("window.__storage.getItem('probatum_task')"))
            finally:
                browser.close()
