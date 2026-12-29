"""Regression checks for the v0.23 browser product surface."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "probatum/api/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "probatum/api/static/index.html").read_text(encoding="utf-8")
CSS = (ROOT / "probatum/api/static/style.css").read_text(encoding="utf-8")


class ProductUISurface(unittest.TestCase):
    def test_primary_product_sections_are_navigable(self):
        for view in ("overview", "tasks", "projects", "reviews", "workflows", "memory", "usage", "account"):
            with self.subTest(view=view):
                self.assertIn(f'["{view}"', APP)

    def test_core_task_lifecycle_surfaces_are_present(self):
        for label in ("Task history", "Project libraries", "Usage and limits", "Account settings", "Download result"):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_product_pages_use_existing_authenticated_api_contracts(self):
        for route in ("/tasks?limit=100", "/reviews?status=PENDING", "/skills", "/usage", "/me", "/tenants"):
            with self.subTest(route=route):
                self.assertIn(route, APP)

    def test_result_report_exposes_checks_evidence_and_limitations(self):
        for label in ("Checks and requirements", "Evidence and source reconciliation", "Evaluation and external actions", "Rejected findings", "Limitations"):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_accessibility_and_responsive_layout_foundations(self):
        self.assertIn('"aria-label": "Main navigation"', APP)
        self.assertIn('aria-live="polite"', HTML)
        self.assertIn('href="#main"', HTML)
        self.assertIn("@media (max-width: 700px)", CSS)
        self.assertIn("prefers-reduced-motion", CSS)

class WorkspaceProductSurface(unittest.TestCase):
    def test_workspace_membership_management_uses_authorized_routes(self):
        self.assertIn('["workspace", "Workspace"]', APP)
        for route in ('/tenants', '/members`, "POST"', '/membership-events', '"PATCH"', '"DELETE"'):
            with self.subTest(route=route):
                self.assertIn(route, APP)
        self.assertIn('function workspacePage()', APP)
        self.assertIn('workspace-card', CSS)

    def test_project_membership_controls_use_existing_contract(self):
        self.assertIn('/projects/${encodeURIComponent(key)}/members', APP)
        self.assertIn('/projects/${encodeURIComponent(ref.value.trim())}/members', APP)
        self.assertIn('Grant project access', APP)
        self.assertIn('Project access is separate from workspace membership', APP)

    def test_ui_does_not_claim_unsupported_tenant_switching_or_project_creation(self):
        self.assertIn('Project creation and renaming are not currently available', APP)
        self.assertIn('does not switch tenant execution context', APP)

class TaskIntakeProductSurface(unittest.TestCase):
    def test_intake_explains_supported_user_journey(self):
        for label in ("Start a task", "What should Probatum accomplish?",
                      "will fill in sensible details", "Compare options",
                      "add documents and other context in the next step"):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_intent_review_identifies_exact_draft_version(self):
        for label in ("Review your task", "Draft version", "Confirm and continue",
                      "One important detail", "only asks when this detail could materially change"):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_saved_intake_remains_reachable_after_model_provider_failure(self):
        self.assertIn("A provider failure can", APP)
        self.assertIn("if (r.data.task_id && (path === \"/tasks\"", APP)

class BackgroundRecordsProductSurface(unittest.TestCase):
    def test_internal_records_are_not_shown_on_the_task_page(self):
        for text in ("Task record", "Execution monitoring"):
            with self.subTest(text=text):
                self.assertNotIn(text, APP)

    def test_human_wait_states_are_explained_and_not_misrepresented_as_resumable(self):
        self.assertIn("Probatum needs one piece of information", APP)
        self.assertIn("Review this plan before Probatum starts", APP)
        self.assertIn("Probatum has safely paused at a checkpoint", APP)
        self.assertIn('"WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL"', APP)
        self.assertIn('"Technical execution details"', APP)

class IntegratedDemoSurface(unittest.TestCase):
    def test_guided_demo_covers_required_product_journey(self):
        for label in ("Guided product demo", "Describe and review the task", "Review context",
                      "Follow execution and recovery", "Inspect assurance and delivery",
                      "Reuse a workflow", "real account tasks", "No sample result is inserted"):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_approved_workflow_invocation_requires_new_user_inputs(self):
        self.assertIn("New request for ${skill.name}", APP)
        self.assertIn("Enter the new inputs for this workflow run", APP)
        self.assertIn("Run with these inputs", APP)
        self.assertIn('request.addEventListener("input"', APP)

    def test_mobile_demo_and_journey_layouts_are_supported(self):
        self.assertIn(".demo-steps", CSS)
        self.assertIn(".journey-list", CSS)
        self.assertIn("@media (max-width:700px)", CSS)
        self.assertIn("button:focus-visible", CSS)


class StructuralRefinement(unittest.TestCase):
    def test_primary_navigation_prioritises_task_work(self):
        primary = APP.split("const primaryPages =", 1)[1].split("const utilityPages =", 1)[0]
        utility = APP.split("const utilityPages =", 1)[1].split("const secondaryPages =", 1)[0]
        secondary = APP.split("const secondaryPages =", 1)[1].split("nav.append(", 1)[0]
        self.assertIn('["overview", "Overview"]', primary)
        self.assertIn('["tasks", "Tasks"]', primary)
        self.assertIn('["reviews", "Reviews"]', primary)
        self.assertIn('["workflows", "Workflows"]', primary)
        self.assertNotIn('["projects",', primary)
        self.assertIn('["projects", "Libraries"]', utility)
        self.assertIn('["usage", "Usage"]', utility)
        self.assertIn('["workspace", "Workspace"]', secondary)
        self.assertIn('["memory", "Memory"]', secondary)
        self.assertIn('["account", "Account settings"]', secondary)

    def test_recent_tasks_are_capped_at_three_with_a_clear_full_history_path(self):
        recent = APP.split("function recentTasks()", 1)[1].split("function taskRows(", 1)[0]
        self.assertIn('api("/tasks?limit=4")', recent)
        self.assertIn("items.slice(0, 3)", recent)
        self.assertIn("View all tasks →", recent)
        self.assertIn('currentView = "tasks"', recent)

    def test_navigation_uses_left_and_right_groups_to_balance_the_full_bar(self):
        account_bar = APP.split("function accountBar()", 1)[1].split("function renderWorkspace", 1)[0]
        self.assertIn('class: "nav-primary"', account_bar)
        self.assertIn('class: "nav-utility"', account_bar)
        self.assertIn(".nav-utility {", CSS)
        self.assertIn("margin-left: auto", CSS)
        self.assertIn("grid-template-columns: repeat(4", CSS)

    def test_overview_is_task_first_and_avoids_duplicate_workflow_panels(self):
        overview = APP.split('if (view === "overview") {', 1)[1].split('if (view === "tasks")', 1)[0]
        self.assertIn('dashboardSummary()', overview)
        self.assertIn('startForm()', overview)
        self.assertIn('recentTasks()', overview)
        self.assertIn('attentionPreview()', overview)
        self.assertIn('demoGuide()', overview)
        self.assertNotIn('overviewWorkflows()', overview)

    def test_task_page_explains_the_next_action(self):
        self.assertIn('function taskNextStep(t)', APP)
        self.assertIn('Review what Probatum understood', APP)
        self.assertIn('Prepare the information for this task', APP)
        self.assertIn('Your deliverable is ready to inspect', APP)
        self.assertIn('taskNextStep(t)', APP)
        self.assertIn('taskHistoryDisclosure(`Confirmed intent', APP)
        self.assertIn('lazyTaskDisclosure("Memory and saved context"', APP)

    def test_result_leads_with_deliverable_and_groups_assurance_details(self):
        self.assertIn('function result(t)', APP)
        self.assertIn('section("Your result"', APP)
        self.assertIn('class: "deliverable-document"', APP)
        self.assertIn('Quality and supporting details', APP)
        for label in ('Checks and requirements', 'Evidence and source reconciliation',
                      'Limitations, rejected findings and recovery', 'Evaluation and external actions',
                      'Artifact identity and assurance provenance'):
            with self.subTest(label=label):
                self.assertIn(label, APP)

    def test_result_preserves_assurance_caveat_and_recorded_evidence(self):
        self.assertIn('not a guarantee that every claim is true', APP)
        self.assertIn('Cross-source reconciliation', APP)
        self.assertIn('External actions taken:', APP)
