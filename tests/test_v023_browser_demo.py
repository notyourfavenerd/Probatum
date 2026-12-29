"""Headless browser acceptance for the v0.23 guided demo and workflow reuse UI."""
from pathlib import Path
import shutil
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser dependency
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "probatum" / "api" / "static"


@unittest.skipUnless(sync_playwright and (shutil.which("chromium") or Path("/usr/bin/chromium").exists()),
                     "Playwright and Chromium are required for browser acceptance")
class BrowserDemoAcceptance(unittest.TestCase):
    def test_intake_review_guided_journey_and_workflow_reuse(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        css = (STATIC / "style.css").read_text(encoding="utf-8")
        js = (STATIC / "app.js").read_text(encoding="utf-8").replace("sessionStorage", "window.__storage")
        html = html.replace('<link rel="stylesheet" href="/static/style.css">', f"<style>{css}</style>")
        shim = r"""<script>
window.__storage={getItem:()=>null,setItem:()=>{},removeItem:()=>{}};
window.__mockCalls=[]; window.__taskState='INTENT_DRAFTED';
window.fetch=async (url,opts={})=>{
 const path=String(url), method=opts.method||'GET';
 window.__mockCalls.push({path,method,body:opts.body||null}); let data={items:[]};
 if(path==='/auth/login') data={access_token:'test-token',user:{email:'demo@example.com'}};
 else if(path==='/tasks?limit=4') data={items:[
  {task_id:'recent-1',original_request:'Recent task one',state:'VERIFIED_COMPLETE',created_at:'2026-12-27T07:00:00Z'},
  {task_id:'recent-2',original_request:'Recent task two',state:'RUNNING',created_at:'2026-12-27T06:00:00Z'},
  {task_id:'recent-3',original_request:'Recent task three',state:'QUEUED',created_at:'2026-12-27T05:00:00Z'},
  {task_id:'recent-4',original_request:'Older task four',state:'FAILED',created_at:'2026-12-26T07:00:00Z'}]};
 else if(path==='/tasks'&&method==='POST') data={task_id:'task-1'};
 else if(path==='/tasks/task-1/confirm'&&method==='POST'){window.__taskState='CONTEXT_READY';data={ok:true};}
 else if(path==='/tasks/task-1') data={task_id:'task-1',original_request:'Compare two project tools for a small team',state:window.__taskState,active:false,contract:{version:1,intent_status:window.__taskState==='CONTEXT_READY'?'CONFIRMED':'DRAFT',desired_outcome:'A concise comparison for a small team',acceptance_criteria:[{text:'Compare the options'}],permitted_assumptions:[],must_preserve:[],prohibited_actions:[],required_deliverables:[],verification_expectations:[],constraints:{},required_approvals:[],authorized_tools:[],decision_critical_unknowns:[],clarification_answers:[]},manifest:window.__taskState==='CONTEXT_READY'?{sources:[],limitations:[]}:null,artifacts:[],sources:[],reviews:[],answers:[],version:1,usage:{}};
 else if(path==='/skills') data={items:[{id:'wf-1',name:'Comparison workflow',version:1,task_family:'research',status:'APPROVED',description:'Reusable comparison'}]};
 else if(path==='/reviews?status=PENDING') data={items:[{id:'review-1',task_id:'task-1',title:'Review a completed deliverable',review_type:'DELIVERABLE_REVIEW',created_at:'2026-12-27T07:00:00Z',instructions:'Inspect the saved deliverable.'}]};
 else if(path==='/skills/wf-1/invoke'&&method==='POST') data={task_id:'task-2'};
 else if(path==='/tasks/task-2') data={task_id:'task-2',original_request:'Compare two project tools for a small team',state:'INTENT_DRAFTED',active:false,contract:{version:1,intent_status:'DRAFT',desired_outcome:'A concise comparison for a small team',acceptance_criteria:[{text:'Compare the options'}],permitted_assumptions:[],must_preserve:[],prohibited_actions:[],required_deliverables:[],verification_expectations:[],constraints:{},required_approvals:[],authorized_tools:[],decision_critical_unknowns:[],clarification_answers:[]},artifacts:[],sources:[],reviews:[],answers:[],version:1,usage:{}};
 return {ok:true,status:200,json:async()=>data};
};
</script>"""
        html = html.replace('<script src="/static/app.js" defer></script>', shim + f"<script>{js}</script>")
        executable = shutil.which("chromium") or "/usr/bin/chromium"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=executable, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.set_default_timeout(6000)
                page.set_default_navigation_timeout(6000)
                page.set_content(html)
                page.get_by_label("Email").fill("demo@example.com")
                page.get_by_label("Password").fill("demo-password")
                page.get_by_role("button", name="Sign in").click()
                page.get_by_role("heading", name="Guided product demo").wait_for()
                self.assertIn("Needs your attention", page.locator("main").inner_text())
                self.assertNotIn("null", page.locator("main").inner_text())
                recent = page.locator("section").filter(has=page.get_by_role("heading", name="Recent tasks"))
                self.assertEqual(recent.locator(".task-row").count(), 3)
                self.assertNotIn("Older task four", recent.inner_text())
                self.assertIn("Showing your 3 most recent tasks.", recent.inner_text())
                self.assertTrue(recent.get_by_role("button", name="View all tasks").is_visible())
                self.assertTrue(page.get_by_role("button", name="Libraries", exact=True).is_visible())
                self.assertTrue(page.get_by_role("button", name="Usage", exact=True).is_visible())
                recent.get_by_role("button", name="View all tasks").click()
                page.get_by_role("heading", name="Task history").wait_for()
                page.get_by_role("button", name="Overview", exact=True).click()
                page.get_by_role("heading", name="Make AI work inspectable.").wait_for()
                page.get_by_text("Explore the five-step judge walkthrough").click()
                self.assertTrue(page.get_by_text("Follow execution and recovery").is_visible())
                page.get_by_role("button", name="Workflows", exact=True).click()
                page.get_by_role("heading", name="Reusable workflows").wait_for()
                self.assertTrue(page.get_by_role("button", name="Libraries", exact=True).is_visible())
                page.get_by_role("button", name="Libraries", exact=True).click()
                page.get_by_role("heading", name="Project libraries").wait_for()
                page.get_by_text("More", exact=True).click()
                self.assertTrue(page.get_by_role("button", name="Memory").is_visible())
                page.get_by_role("button", name="Memory").click()
                page.get_by_role("heading", name="Memory centre").wait_for()

                # Return to the overview after checking secondary navigation.
                page.get_by_role("button", name="Overview", exact=True).click()
                page.get_by_role("heading", name="Make AI work inspectable.").wait_for()

                # Verify the result renderer presents common Markdown structures and
                # opens evidence disclosures without inserting untrusted HTML.
                page.evaluate("""() => {
                  const sample = [
                    '# Findings',
                    'A **supported** conclusion with [F1].',
                    '',
                    '- First finding',
                    '- Second finding',
                    '',
                    '| Option | Score |',
                    '|---|---:|',
                    '| Alpha | 8 |',
                    '',
                    '> A recorded limitation.',
                    '',
                    '<script>window.__unsafeMarkdownRan = true</script>'
                  ].join(String.fromCharCode(10));
                  const rendered = reportView(sample, {
                    F1: {quote: 'Relevant source passage', source_ref: 'source-1', source_type: 'web'}
                  }, {F1: 'SUPPORTED'});
                  rendered.id = 'markdown-acceptance-fixture';
                  document.querySelector('main').append(rendered);
                }""")
                report = page.locator("#markdown-acceptance-fixture")
                self.assertEqual(report.locator("h2").inner_text(), "Findings")
                self.assertEqual(report.locator("strong").inner_text(), "supported")
                self.assertEqual(report.locator("ul li").count(), 2)
                self.assertEqual(report.locator("table td").first.inner_text(), "Alpha")
                self.assertIn("<script>", report.inner_text())
                self.assertFalse(page.evaluate("Boolean(window.__unsafeMarkdownRan)"))
                report.get_by_role("button", name="F1").click()
                self.assertIn("Relevant source passage", report.inner_text())
                self.assertIn("source-1", report.inner_text())

                page.evaluate("""() => {
                  const task = {task_id:'fixture-task', artifacts:[{node_id:'assurance_record', artifact_id:'assurance-1', sha256:'abc123', content:{
                    final_status:'VERIFIED_COMPLETE', deliverable:{markdown:['# Completed comparison','','The selected option is supported by the supplied evidence.'].join(String.fromCharCode(10))},
                    evidence:{verified:[{id:'F1',quote:'A supporting passage',source_ref:'source-1'}],statements:[],rejected:[]},
                    checks_run:[{gate:'citation_support',result:'PASS',scope:'All cited claims'}],
                    requirements:[{text:'Compare both options',disposition:'SATISFIED'}], status_reasons:[], deviations:[], recovery:[], limitations:[],
                    evaluation:{independence_level:'LIMITED',note:'Automated review'}, tools_and_actions:{external_side_effects:'None'},
                    evidence_reconciliation:{status:'NOT_APPLICABLE',assessed_pair_count:0,candidate_pair_count:0,candidate_conflicts:[],limitations:[]}
                  }}]};
                  const output = result(task); output.id='assurance-result-fixture'; document.querySelector('main').append(output);
                }""")
                output = page.locator("#assurance-result-fixture")
                self.assertIn("Your result", output.inner_text())
                self.assertIn("Completed comparison", output.inner_text())
                self.assertIn("Required checks passed", output.inner_text())
                self.assertIn("Quality and supporting details", output.inner_text())
                self.assertTrue(output.get_by_role("button", name="Download result").is_visible())
                self.assertTrue(output.get_by_role("button", name="Copy text").is_visible())
                self.assertEqual(output.locator(".assurance-explorer details").count(), 5)
                output.locator(".assurance-explorer details").first.locator("summary").click()
                self.assertIn("1/1", output.locator(".result-quality-summary").inner_text())
                page.evaluate("""() => {
                  const incomplete = result({task_id:'incomplete-fixture', artifacts:[{node_id:'assurance_record', content:{
                    final_status:'REVIEW_REQUIRED', required_gates:['citations'], deliverable:{markdown:''},
                    checks_run:[{gate:'citations',result:'UNKNOWN',scope:'Citation completeness'}],
                    requirements:[{text:'Include current market figures',disposition:'UNKNOWN'}],
                    limitations:['The supplied market report does not include publication dates.']
                  }}]});
                  incomplete.id='incomplete-result-fixture'; document.querySelector('main').append(incomplete);
                }""")
                incomplete = page.locator("#incomplete-result-fixture")
                self.assertIn("Needs review", incomplete.inner_text())
                self.assertIn("Some claims may not have complete source citations.", incomplete.inner_text())
                self.assertIn("No deliverable was saved", incomplete.inner_text())
                self.assertEqual(incomplete.locator(".deliverable-document").count(), 0)
                self.assertEqual(incomplete.get_by_role("button", name="Download result").count(), 0)

                page.get_by_label("What should Probatum accomplish?").fill("Compare two project tools for a small team.")
                page.get_by_role("button", name="Create task and review intent").click()
                page.get_by_role("heading", name="Review your task").wait_for()
                page.get_by_role("button", name="Confirm and continue").click()
                page.get_by_role("heading", name="Run").wait_for()
                journey = page.get_by_role("navigation", name="Task journey")
                self.assertIn("Sources", journey.inner_text())
                self.assertIn("Current stage", journey.inner_text())
                self.assertIn("Your task is ready to run", page.locator(".task-next-step").inner_text())

                page.get_by_role("button", name="Workflows", exact=True).click()
                request = page.get_by_label("New request for Comparison workflow")
                request.fill("Compare two different scheduling tools for a 12-person team.")
                page.get_by_role("button", name="Run with these inputs").click()
                page.get_by_role("heading", name="Review your task").wait_for()
                calls = page.evaluate("window.__mockCalls")
                invocation = next(x for x in calls if x["path"] == "/skills/wf-1/invoke")
                self.assertIn("12-person team", invocation["body"])

                page.evaluate("""() => {
                  window.__taskDrawCallStart = window.__mockCalls.length;
                  const task = {task_id:'completed-task',original_request:'Prepare a short comparison',state:'VERIFIED_COMPLETE',version:1,
                    contract:{version:1,intent_status:'CONFIRMED',desired_outcome:'A concise comparison',acceptance_criteria:[{text:'Compare both options'}],
                      permitted_assumptions:[],must_preserve:[],prohibited_actions:[],required_deliverables:[],verification_expectations:[],constraints:{},
                      required_approvals:[],authorized_tools:[],decision_critical_unknowns:[],clarification_answers:[]},
                    answers:[],sources:[],reviews:[],active:false,usage:{},artifacts:[{node_id:'assurance_record',artifact_id:'assurance-1',sha256:'abc123',content:{
                      final_status:'VERIFIED_COMPLETE',deliverable:{markdown:'# Completed comparison'},
                      evidence:{verified:[],statements:[],rejected:[]},checks_run:[],requirements:[],status_reasons:[],deviations:[],recovery:[],limitations:[],
                      evaluation:{independence_level:'LIMITED',note:'Automated review'},tools_and_actions:{external_side_effects:'None'},
                      evidence_reconciliation:{status:'NOT_APPLICABLE',assessed_pair_count:0,candidate_pair_count:0,candidate_conflicts:[],limitations:[]}
                    }}]};
                  draw(task);
                }""")
                self.assertTrue(page.locator(".task-history-detail").count() >= 2)
                self.assertFalse(page.locator(".task-history-detail").first.evaluate("node => node.open"))
                task_calls = page.evaluate("window.__mockCalls.slice(window.__taskDrawCallStart).map(x=>x.path)")
                self.assertNotIn("/memory?include_stale=true", task_calls)
                page.locator(".task-memory-disclosure > summary").click()
                page.get_by_role("heading", name="Memory centre").wait_for()
                task_calls = page.evaluate("window.__mockCalls.slice(window.__taskDrawCallStart).map(x=>x.path)")
                self.assertIn("/memory?include_stale=true", task_calls)

                page.set_viewport_size({"width": 390, "height": 844})
                self.assertTrue(page.locator("main").is_visible())
                self.assertTrue(page.get_by_role("navigation", name="Main navigation").is_visible())
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
            finally:
                browser.close()
