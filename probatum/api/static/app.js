"use strict";
const $ = (s) => document.querySelector(s);
let token = sessionStorage.getItem("probatum_token") || "";
let taskId = sessionStorage.getItem("probatum_task") || "";
let timer = null;
let currentView = "overview";
let overviewDataPromise = null;
let loadRetryCount = 0;
let actionInFlight = false;

function appendChildContent(parent, child) {
  if (child == null || child === false || child === true) return;
  if (Array.isArray(child)) {
    for (const nested of child) appendChildContent(parent, nested);
    return;
  }
  if (typeof child === "string" || typeof child === "number") {
    parent.append(document.createTextNode(String(child)));
    return;
  }
  // Only append actual DOM nodes. Passing a nested array or plain object to
  // Element.append() coerces it to text such as [object HTMLParagraphElement].
  if (typeof child === "object" && typeof child.nodeType === "number") parent.append(child);
}

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v === true) n.setAttribute(k, "");
    else if (v !== false && v != null) n.setAttribute(k, v);
  }
  for (const child of kids) appendChildContent(n, child);
  return n;
}
const section = (title, ...kids) => el("section", null, el("h2", null, title), ...kids);
const say = (t) => { const m = $("#msg"); m.hidden = !t; m.textContent = t || ""; };
function errorText(value, fallback = "Something went wrong") {
  if (typeof value === "string" && value.trim()) return value;
  if (Array.isArray(value)) {
    const messages = value.map((item) => {
      if (typeof item === "string") return item;
      if (item && typeof item === "object") return item.msg || item.message || item.detail || JSON.stringify(item);
      return String(item);
    }).filter(Boolean);
    if (messages.length) return messages.join("; ");
  }
  if (value && typeof value === "object") return value.message || value.detail || JSON.stringify(value);
  return fallback;
}

async function api(path, method = "GET", body) {
  let r;
  try {
    r = await fetch(path, { method, headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined });
  } catch (_) {
    return { ok: false, status: 0, data: { error: "Could not reach Probatum. Check your connection and try again." } };
  }
  const data = await r.json().catch(() => ({}));
  if (r.status === 401) { token = ""; sessionStorage.removeItem("probatum_token"); sessionStorage.removeItem("probatum_user"); }
  return { ok: r.ok, status: r.status, data };
}
async function uploadDocument(path, file, targetLabel, reload = true) {
  say(`Uploading ${file.name}…`);
  const form = new FormData();
  form.append("upload", file, file.name);
  let response;
  try { response = await fetch(path, { method: "POST", headers: { Authorization: "Bearer " + token }, body: form }); }
  catch (_) {
    const error = "Could not upload the file because Probatum is unreachable. Check your connection and try again.";
    say(error);
    if (reload) await load();
    return { ok: false, error };
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = errorText(data.error ?? data.detail, `Upload to ${targetLabel} failed.`);
    say(error);
    if (reload) await load();
    return { ok: false, error, data };
  }
  const blocks = data.added ?? data.blocks?.length ?? data.total_pages ?? 0;
  const notes = [];
  if (data.quarantined) notes.push(`Quarantined: ${(data.quarantine_reasons || []).join(", ") || "security checks did not clear this file"}.`);
  if (data.ocr_required_refs?.length) notes.push(`${data.ocr_required_refs.length} scanned page(s) need text recognition.`);
  if (data.ocr_required_pages?.length) notes.push(`Scanned PDF pages requiring text recognition: ${data.ocr_required_pages.join(", ")}.`);
  if (data.ocr_failed_refs?.length) notes.push(`${data.ocr_failed_refs.length} text-recognition block(s) failed and remain unavailable.`);
  if (data.malware_scan?.status === "NOT_CONFIGURED") notes.push("Malware scanning was not configured; this limitation is recorded in the source metadata and assurance result.");
  if (data.limitations?.length) notes.push(`Limitations: ${data.limitations.join("; ")}.`);
  say(`Saved ${blocks} extracted source block(s) from ${data.filename || file.name} to ${targetLabel}.` + (notes.length ? ` ${notes.join(" ")}` : ""));
  const ocrNeeded = targetLabel === "this task" && String(file.name || "").toLowerCase().endsWith(".pdf") &&
    ((data.blocks || []).some((block) => block.status === "OCR_REQUIRED") || (data.ocr_required_pages || []).length > 0);
  let ocrResult = null;
  if (ocrNeeded && confirm("This PDF appears to contain scanned pages. Would you like Probatum to run text recognition so those pages can be used?")) {
    ocrResult = await uploadDocument(`/tasks/${taskId}/context/pdf/ocr`, file, "this task (text recognition)", false);
  }
  if (reload) await load();
  return { ok: true, data, ocrResult };
}

async function runSelectedPdfOcr(taskIdValue, fileInput) {
  const file = fileInput.files?.[0];
  if (!file) return say("Choose a PDF first.");
  if (!file.name.toLowerCase().endsWith(".pdf")) return say("OCR is available only for PDF files.");
  return uploadDocument(`/tasks/${taskIdValue}/context/pdf/ocr`, file, "this task (OCR pass)");
}

async function act(path, body, method = "POST", progressMessage = "") {
  // Guard every primary task action against accidental double submission.
  if (actionInFlight) return;
  actionInFlight = true;
  try {
    say(progressMessage);
    const r = await api(path, method, body);
    if (r.status === 401) say("Your session expired or is no longer valid. Please sign in again.");
    else if (!r.ok) say(errorText(r.data.error ?? r.data.detail) + (r.data.retry ? " Your work is saved. Try again." : ""));
    // Intake is persisted before the model drafts intent. A provider failure can
    // therefore return 503 with a durable task_id; keep that task reachable.
    if (r.data.task_id && (path === "/tasks" || path.endsWith("/invoke"))) {
      taskId = r.data.task_id; currentView = "overview"; sessionStorage.setItem("probatum_task", taskId);
    }
    await load();
  } finally {
    actionInFlight = false;
  }
}

async function load() {
  clearTimeout(timer);
  if (!token) return draw(null);
  if (!taskId) return draw(null);
  const r = await api("/tasks/" + encodeURIComponent(taskId));
  if (r.status === 404) { loadRetryCount = 0; taskId = ""; sessionStorage.removeItem("probatum_task"); return draw(null); }
  if (r.status === 401) { loadRetryCount = 0; taskId = ""; sessionStorage.removeItem("probatum_task"); draw(null); say("Your session expired or is no longer valid. Please sign in again."); return; }
  if (r.ok) {
    loadRetryCount = 0;
    draw(r.data);
    if (r.data.active || (r.data.workflow && r.data.workflow.active)) timer = setTimeout(load, 2000);
  } else {
    // A transient network/server error must not strand an active task on a
    // stale screen. Keep the last saved UI visible and retry with backoff.
    say(r.status === 0 || r.status >= 500
      ? "Connection interrupted. Your saved task is safe; Probatum is trying to reconnect."
      : errorText(r.data.error ?? r.data.detail, "Could not load this task. Please retry."));
    if (r.status === 0 || r.status >= 500) {
      loadRetryCount = Math.min(loadRetryCount + 1, 5);
      const delay = Math.min(30000, 2000 * (2 ** (loadRetryCount - 1)));
      timer = setTimeout(load, delay);
    }
  }
}

function taskJourney(t) {
  const state = String(t.state || "");
  const hasAssurance = (t.artifacts || []).some((a) => a.node_id === "assurance_record");
  const steps = [
    ["Intent", ["RECEIVED", "GATEWAY_RECORDED", "INTENT_DRAFTED", "CLARIFICATION_REQUIRED", "INTENT_CONFIRMED"].includes(state)],
    ["Sources", !!t.manifest || ["INTENT_CONFIRMED", "CONTEXT_COLLECTING", "CONTEXT_INSUFFICIENT", "CONTEXT_READY"].includes(state)],
    ["Execution", !!t.plan || ["COMPILED", "PLANNED", "PLAN_VALIDATED", "QUEUED", "RUNNING", "PAUSED_RETRYABLE", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL", "ASSEMBLED"].includes(state)],
    ["Assurance", hasAssurance || ["ASSURING", "REPAIR_PENDING", "REVIEW_REQUIRED"].includes(state)],
    ["Delivery", hasAssurance]
  ];
  let active = 0;
  if (hasAssurance) active = 4;
  else if (["ASSURING", "REPAIR_PENDING", "REVIEW_REQUIRED"].includes(state)) active = 3;
  else if (steps[2][1]) active = 2;
  else if (steps[1][1]) active = 1;
  const list = el("ol", { class: "task-journey-list" }, steps.map(([name], index) => {
    const complete = index < active || (index === 4 && hasAssurance);
    const current = index === active && !complete;
    return el("li", { class: `journey-step${complete ? " is-complete" : ""}${current ? " is-current" : ""}` },
      el("span", { class: "journey-number", "aria-hidden": "true" }, complete ? "✓" : String(index + 1)),
      el("span", null, el("strong", null, name), current ? el("small", null, "Current stage") : null));
  }));
  const nav = el("nav", { class: "task-journey", "aria-label": "Task journey" }, list);
  return nav;
}

function taskHistoryDisclosure(title, content) {
  return el("details", { class: "task-history-detail" }, el("summary", null, title), content);
}

function lazyTaskDisclosure(title, description, renderContent) {
  const disclosure = el("details", { class: "task-history-detail task-memory-disclosure" },
    el("summary", null, title), el("p", { class: "small soft" }, description));
  let loaded = false;
  disclosure.addEventListener("toggle", () => {
    if (!disclosure.open || loaded) return;
    loaded = true;
    disclosure.append(renderContent());
  });
  return disclosure;
}

function pendingReviewFor(t, types = []) {
  return (t.reviews || []).find((review) => review.status === "PENDING" && (!types.length || types.includes(review.review_type))) || null;
}

function taskNextStep(t) {
  const state = String(t.state || "");
  const hasAssurance = (t.artifacts || []).some((a) => a.node_id === "assurance_record");
  const resultNeedsReview = t.outcome === "REVIEW_REQUIRED" || state === "REVIEW_REQUIRED";
  const approval = pendingReviewFor(t, ["PLAN_APPROVAL"]);
  const checkpointReview = pendingReviewFor(t, ["EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"]);
  const waitingNodes = (t.plan?.nodes || []).filter((node) => ["WAITING_FOR_INPUT", "WAITING_FOR_APPROVAL"].includes(node.status));
  let label = "IN THIS TASK";
  let title = "Follow the task journey";
  let description = "The sections below show the task record and the actions available at this stage.";
  let action = false;
  if (hasAssurance && !resultNeedsReview && !["WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_USER"].includes(state)) {
    label = "DELIVERED";
    title = "Your deliverable is ready to inspect";
    description = "Start with the completed work. Open the assurance details only when you want to inspect the checks, supporting evidence and limitations.";
  } else if (["RECEIVED", "GATEWAY_RECORDED", "INTENT_DRAFTED", "CLARIFICATION_REQUIRED"].includes(state)) {
    label = "NEXT STEP · INTENT";
    title = "Review what Probatum understood";
    description = "Confirm the task as written or correct anything important. Probatum will not ask you to fill in details it can safely infer.";
  } else if (["INTENT_CONFIRMED", "CONTEXT_COLLECTING", "CONTEXT_INSUFFICIENT"].includes(state)) {
    label = "NEXT STEP · SOURCES";
    title = "Prepare the information for this task";
    description = "Add documents or let Probatum find relevant information. It will check for important gaps and guide you only when needed.";
  } else if (state === "CONTEXT_READY") {
    label = "NEXT STEP · EXECUTION";
    title = "Your task is ready to run";
    description = "Probatum has prepared the work. Start when the proposed task and permissions match what you intended.";
  } else if (resultNeedsReview) {
    label = "REVIEW THE RESULT";
    title = "The result needs your attention";
    description = "Probatum completed its checks but could not establish that every required condition was met. Inspect the result and the recorded limitations before relying on it.";
    action = true;
  } else if (state === "WAITING_FOR_APPROVAL") {
    label = "ONE DECISION NEEDED";
    title = "Review this plan before Probatum starts";
    const reasons = approval?.snapshot?.required_approvals || t.approval_required_items || [];
    description = reasons.length
      ? `Your approval is needed for: ${reasons.map((item) => String(item).replaceAll("_", " ")).join("; ")}. Review the proposed steps below, then approve or stop this run.`
      : "This task has an approval requirement. Review the proposed steps below, then approve or stop this run.";
    action = true;
  } else if (state === "WAITING_FOR_REVIEW") {
    label = "REVIEW NEEDED";
    title = "Probatum has safely paused at a checkpoint";
    const reason = checkpointReview?.snapshot?.pause_reason;
    description = `${reason ? `${reason} ` : "Your completed work is saved. "}Review the checkpoint below. Approving continues from this point; rejecting stops this run.`;
    action = true;
  } else if (state === "WAITING_FOR_USER") {
    label = "ONE DETAIL NEEDED";
    title = "Probatum needs one piece of information";
    const request = waitingNodes.map((node) => node.user_question || node.input_request || node.question).find(Boolean);
    description = request ? String(request) : "A required step cannot continue without your input. See the highlighted step below for the specific detail needed.";
    action = true;
  } else if (state === "WAITING_FOR_EXTERNAL") {
    label = "WAITING ON A SERVICE";
    title = "An external service is not ready yet";
    description = "Your completed work is saved. Probatum has paused rather than guessing or recording an external action as complete.";
  } else if (state === "PAUSED_RETRYABLE") {
    const failed = (t.plan?.nodes || []).find((node) => node.status === "FAILED_RETRYABLE");
    const category = failed?.failure_category;
    const recoveryText = {
      RATE_LIMITED: "A connected service is temporarily receiving too many requests.",
      PROVIDER_UNAVAILABLE: "A connected AI service is temporarily unavailable.",
      NETWORK_TRANSIENT: "A temporary connection problem interrupted one step.",
      TRANSIENT_INFRASTRUCTURE: "A temporary service or infrastructure problem interrupted one step.",
      INVALID_MODEL_RESPONSE: "A service returned a response Probatum could not safely use."
    }[category] || "A temporary issue interrupted one step.";
    label = "RETRY AVAILABLE";
    title = "Your completed work is safe";
    description = `${recoveryText} Probatum kept the completed steps. Resume to retry only the unfinished work.`;
    action = true;
  } else if (["FAILED", "FAILED_FINAL", "BLOCKED"].includes(state) || (state === "FINALIZED" && ["FAILED", "BLOCKED"].includes(t.outcome))) {
    label = "TASK STOPPED";
    title = "Probatum could not complete this task";
    description = "Your saved work and the step that stopped are available below. Review the explanation before deciding whether to correct the task and try again.";
  } else if (["RUNNING", "QUEUED", "ASSEMBLED", "ASSURING", "REPAIR_PENDING"].includes(state)) {
    label = "IN PROGRESS";
    title = state === "REPAIR_PENDING" ? "Probatum is fixing an issue and checking the work again" : "Probatum is working on your task";
    description = "You don't need to do anything right now. Completed work is saved, and Probatum will ask only if a decision is genuinely needed.";
  }
  return el("aside", { class: `task-next-step${hasAssurance ? " is-delivered" : ""}${action ? " needs-action" : ""}`, "aria-label": "Task guidance" },
    el("span", { class: "eyebrow" }, label),
    el("strong", null, title),
    el("p", { class: "small soft" }, description));
}

function draw(t) {
  const main = $("#main");
  main.replaceChildren();
  if (!token) return main.append(tokenForm());
  main.append(accountBar());
  if (!t) { renderWorkspace(currentView); return; }
  main.append(el("div", { class: "task-view-toolbar" },
    el("button", { class: "quiet", type: "button", onclick: () => {
      taskId = ""; currentView = "overview"; sessionStorage.removeItem("probatum_task"); say(""); load();
    } }, "Start a new task")));
  const hasAssurance = (t.artifacts || []).some((a) => a.node_id === "assurance_record");
  if ((t.source_revocation_alerts || []).length) main.append(section("Source access revoked",
    el("p", { class: "warn" }, "One or more sources used by this task were subsequently revoked by their owner. Saved copies have been redacted, but existing generated artifacts are retained as historical records and may need to be rerun or reassessed."),
    el("ul", { class: "small" }, t.source_revocation_alerts.map((event) => el("li", null,
      `${event.event_type}: ${event.payload?.source_ref || event.payload?.source_source_id || "source"} · ${event.at || ""}`)))));
  // Completed work is the primary view. The task journey and request remain
  // available, but no longer sit between a returning user and their result.
  if (hasAssurance) main.append(result(t));
  const needsGuidance = !hasAssurance || t.outcome === "REVIEW_REQUIRED" || ["REVIEW_REQUIRED", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL"].includes(t.state);
  if (needsGuidance) main.append(taskJourney(t), taskNextStep(t));
  else main.append(taskHistoryDisclosure("Task journey", taskJourney(t)));
  main.append(el("section", { class: "task-request-card" },
    el("div", { class: "task-request-heading" },
      el("span", { class: "eyebrow" }, "CURRENT TASK"),
      el("span", { class: `status-pill ${String(t.state || "").toLowerCase()}` }, human(t.state || "unknown"))),
    el("p", null, t.original_request)));
  if (["RUNNING", "ASSEMBLED", "ASSURING", "REPAIR_PENDING"].includes(t.state)) main.append(lazyTaskDisclosure(
    "More controls · pause and request a review",
    "Most tasks do not need an interruption. Use this only when you want a person to inspect progress before Probatum continues.",
    () => el("div", { class: "advanced-task-controls" },
      el("p", { class: "small soft" }, t.execution_control?.pause_requested
        ? "A pause has been requested. Probatum will stop after the current safe checkpoint is saved."
        : "Probatum will finish the current step, save its result, and then pause for review."),
      el("button", { class: "quiet", disabled: !!t.execution_control?.pause_requested, onclick: async () => {
        const r = await api(`/tasks/${t.task_id}/pause`, "POST", { reason: "The user requested a review of the current progress.",
          title: "Review task progress", instructions: "Inspect the saved progress and evidence, then decide whether Probatum should continue." });
        if (!r.ok) return say(r.data.error || "Could not request a review checkpoint.");
        say(r.data.message || "Review checkpoint requested."); await load();
      } }, t.execution_control?.pause_requested ? "Pause requested" : "Pause at the next safe checkpoint"))));
  const pastContext = hasAssurance || ["COMPILED", "PLANNED", "PLAN_VALIDATED", "QUEUED", "RUNNING", "PAUSED_RETRYABLE",
    "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL", "ASSEMBLED", "ASSURING", "REPAIR_PENDING", "REVIEW_REQUIRED"].includes(t.state);
  if (t.contract) {
    const intentPanel = intent(t);
    main.append(pastContext && !["INTENT_DRAFTED", "CLARIFICATION_REQUIRED"].includes(t.state)
      ? taskHistoryDisclosure(`Confirmed intent · version ${t.contract.version}`, intentPanel)
      : intentPanel);
  } else main.append(section("Understanding your request", el("p", null, "The request is saved but not yet interpreted."),
    el("button", { onclick: () => act(`/tasks/${t.task_id}/retry`) }, "Try again")));
  const contextCollecting = ["INTENT_CONFIRMED", "CONTEXT_COLLECTING", "CONTEXT_INSUFFICIENT"].includes(t.state);
  if (contextCollecting) main.append(contextForm(t));
  else if (t.sources?.length) {
    const sourcesPanel = sourceManager(t);
    main.append(pastContext ? taskHistoryDisclosure(`Saved sources · ${t.sources.length} item(s)`, sourcesPanel) : sourcesPanel);
  }
  if (t.manifest) {
    const contextPanel = manifest(t);
    main.append(pastContext ? taskHistoryDisclosure("Context review record", contextPanel) : contextPanel);
  }
  if (t.state === "CONTEXT_READY") main.append(runForm(t));
  if (t.plan) {
    const progressPanel = progress(t);
    main.append(hasAssurance ? taskHistoryDisclosure(`Execution record · ${countLabel(t.plan.nodes?.length || 0, "step")}`, progressPanel) : progressPanel);
  }
  if ((t.reviews || []).length || t.state === "WAITING_FOR_APPROVAL" || hasAssurance) main.append(reviewPanel(t));
  if (hasAssurance) main.append(skillPanel(t));
  main.append(lazyTaskDisclosure("Memory and saved context", "Open memory tools when you need to inspect or update saved preferences and project context.", memoryPanel));
  if (t.execution_failure) main.append(section("Stopped", el("p", { class: "bad" }, t.execution_failure.reason),
    el("p", { class: "soft" }, "Result: " + t.outcome.toLowerCase() + ". See the failed step under Progress.")));
}


function tokenForm() {
  const email = el("input", { type: "email", id: "account-email", autocomplete: "email", required: true, placeholder: "you@example.com" });
  const password = el("input", { type: "password", id: "account-password", autocomplete: "current-password", required: true, placeholder: "Your password" });
  const legacy = el("input", { type: "password", id: "tok", autocomplete: "off", placeholder: "Optional server demo token" });
  const signIn = el("button", { onclick: () => accountRequest("/auth/login", email.value, password.value, [signIn, register]) }, "Sign in");
  const register = el("button", { class: "quiet", onclick: () => accountRequest("/auth/register", email.value, password.value, [signIn, register]) }, "Create account");
  const account = section("Your account",
    el("p", { class: "small soft" }, "Create a private account or sign in. Your tasks and saved memory are scoped to your account."),
    el("label", { for: "account-email" }, "Email"), email,
    el("label", { for: "account-password" }, "Password"), password,
    el("p", { class: "small soft" }, "New accounts need a password of at least 12 characters."),
    signIn, register);
  const demo = el("details", { class: "task-history-detail development-access" },
    el("summary", null, "Development access (optional)"),
    el("p", { class: "small soft" }, "For private demo deployments that use a shared access token. Most people should sign in with an account instead."),
    el("label", { for: "tok" }, "Access token"), legacy,
    el("button", { class: "quiet", onclick: () => { if (!legacy.value.trim()) return say("Enter the demo access token first."); token = legacy.value.trim(); sessionStorage.setItem("probatum_token", token); load(); } }, "Continue with demo token"));
  return el("div", null, account, demo);
}

async function accountRequest(path, email, password, buttons = []) {
  say("");
  if (!email.trim() || !password) return say("Enter your email address and password to continue.");
  for (const button of buttons) { button.disabled = true; }
  try {
    const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: email.trim(), password }) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) return say(errorText(data.error ?? data.detail, "Unable to authenticate."));
    token = data.access_token;
    sessionStorage.setItem("probatum_token", token);
    sessionStorage.setItem("probatum_user", JSON.stringify(data.user || {}));
    taskId = ""; loadRetryCount = 0; sessionStorage.removeItem("probatum_task");
    await load();
  } catch (_) {
    say("Probatum could not be reached. Check your connection and try again.");
  } finally {
    for (const button of buttons) button.disabled = false;
  }
}

function accountBar() {
  let label = "Signed in";
  try { const user = JSON.parse(sessionStorage.getItem("probatum_user") || "{}"); if (user.email) label = `Signed in as ${user.email}`; } catch (_) {}
  const nav = el("nav", { class: "app-nav", "aria-label": "Main navigation" });
  const navigate = (id) => {
    currentView = id; taskId = ""; sessionStorage.removeItem("probatum_task"); clearTimeout(timer);
    load().then(() => { const main = $("#main"); if (main) main.focus(); });
  };
  const makePageButton = ([id, title]) => el("button", { class: `nav-button${currentView === id ? " active" : ""}`,
    "aria-current": currentView === id ? "page" : null, onclick: () => navigate(id) }, title);
  const primaryPages = [["overview", "Overview"], ["tasks", "Tasks"],
    ["reviews", "Reviews"], ["workflows", "Workflows"]];
  // Keep useful workspace destinations visible, balanced to the right of the main task tabs.
  const utilityPages = [["projects", "Libraries"], ["usage", "Usage"]];
  const secondaryPages = [["workspace", "Workspace"], ["memory", "Memory"],
    ["account", "Account settings"]];
  nav.append(
    el("div", { class: "nav-primary", "aria-label": "Core workspace" },
      primaryPages.map(makePageButton)),
    el("div", { class: "nav-utility", "aria-label": "Workspace utilities" },
      utilityPages.map(makePageButton)),
    el("details", { class: `nav-more${secondaryPages.some(([id]) => currentView === id) ? " has-active" : ""}` },
      el("summary", null, "More"),
      el("div", { class: "nav-more-menu" }, secondaryPages.map(([id, title]) => el("button", {
        class: `nav-button${currentView === id ? " active" : ""}`,
        "aria-current": currentView === id ? "page" : null,
        onclick: (event) => { event?.stopPropagation?.(); event?.currentTarget?.closest("details")?.removeAttribute("open"); navigate(id); }
      }, title))))
  );
  return el("div", null,
    el("section", { class: "account-bar" }, el("span", { class: "small soft" }, label),
      el("div", { class: "account-actions" },
        el("button", { class: "quiet", onclick: showSessions }, "Sessions"),
        el("button", { class: "quiet", onclick: logout }, "Sign out"))), nav);
}

function renderWorkspace(view) {
  const main = $("#main");
  if (view === "overview") {
    overviewDataPromise = null;
    const layout = el("div", { class: "overview-grid" },
      el("div", { class: "overview-main" }, startForm(), recentTasks()),
      el("aside", { class: "overview-side", "aria-label": "Workspace actions" },
        attentionPreview(), demoGuide()));
    main.append(el("div", { class: "page-heading" }, el("div", null,
      el("p", { class: "eyebrow" }, "YOUR WORKSPACE"),
      el("h2", null, "Make AI work inspectable."),
      el("p", { class: "soft" }, "Start a task, follow its execution, and inspect the evidence behind its result.")),
      el("button", { onclick: () => { $("#req")?.focus(); } }, "New task")),
      dashboardSummary(), layout);
    return;
  }
  if (view === "tasks") { main.append(tasksPage()); return; }
  if (view === "projects") { main.append(projectsPage()); return; }
  if (view === "workspace") { main.append(workspacePage()); return; }
  if (view === "reviews") { main.append(reviewQueue()); return; }
  if (view === "workflows") { main.append(workflowLibrary()); return; }
  if (view === "memory") { main.append(memoryPanel()); return; }
  if (view === "usage") { main.append(usagePage()); return; }
  if (view === "account") { main.append(accountPage()); return; }
  main.append(startForm(), recentTasks());
}


function demoGuide() {
  const steps = [
    ["1. Describe and review the task", "Describe what you need, review Probatum’s interpretation and confirm it.", "Start a task", () => {
      currentView = "overview"; taskId = ""; sessionStorage.removeItem("probatum_task"); load().then(() => $("#req")?.focus());
    }],
    ["2. Review context", "Add task or project sources, inspect extraction status and confirm context sufficiency.", "Open tasks", () => { currentView = "tasks"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); }],
    ["3. Follow execution and recovery", "Inspect the plan, completed steps, waits, failures and any bounded repair.", "View task history", () => { currentView = "tasks"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); }],
    ["4. Inspect assurance and delivery", "Open a completed task to inspect checks, evidence, limitations and download its deliverable.", "Open reviews", () => { currentView = "reviews"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); }],
    ["5. Reuse a workflow", "Save and approve a workflow, then invoke that approved version with a different request.", "Open workflows", () => { currentView = "workflows"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); }]
  ];
  const details = el("details", { class: "demo-details" },
    el("summary", null, "Explore the five-step judge walkthrough"),
    el("p", { class: "small soft" }, "A practical route from intent confirmation to evidence-backed delivery."),
    el("ol", { class: "demo-steps" }, steps.map(([title, detail, action, run]) =>
      el("li", null, el("div", null, el("strong", null, title), el("p", { class: "small soft" }, detail)),
        el("button", { class: "quiet", onclick: run }, action)))),
    el("p", { class: "small soft" }, "This walkthrough uses real account tasks. No sample result is inserted or marked complete. Providers, permissions and human approvals may affect which checkpoints appear."));
  return section("Guided product demo", details);
}

function overviewData() {
  if (!overviewDataPromise) overviewDataPromise = Promise.all([
    api("/tasks?limit=100"), api("/reviews?status=PENDING")
  ]);
  return overviewDataPromise;
}

function dashboardSummary() {
  const panel = el("div", { class: "workspace-snapshot", "aria-label": "Workspace summary" },
    el("span", { class: "small soft" }, "Loading workspace activity…"));
  overviewData().then(([tasks, reviews]) => {
    if (!panel.isConnected) return;
    panel.replaceChildren();
    const items = tasks.ok ? tasks.data.items || [] : [];
    const pending = reviews.ok ? reviews.data.items || [] : [];
    const active = items.filter(x => ["RUNNING", "ASSEMBLED", "ASSURING", "REPAIR_PENDING", "QUEUED", "CONTEXT_COLLECTING"].includes(x.state)).length;
    const metrics = [
      ["Saved tasks", tasks.ok ? String(items.length) : "—"],
      ["In progress", tasks.ok ? String(active) : "—"],
      ["Awaiting your decision", reviews.ok ? String(pending.length) : "—"]
    ];
    panel.append(...metrics.map(([label, value]) => el("div", { class: "snapshot-metric" },
      el("strong", null, value), el("span", { class: "small soft" }, label))));
    if (!tasks.ok || !reviews.ok) panel.append(el("span", { class: "small warn snapshot-warning" }, "Some activity could not be loaded. Open Tasks or Reviews to retry."));
  });
  return panel;
}

function attentionPreview() {
  const panel = section("Needs your attention", el("p", { class: "small soft" }, "Checking for pending decisions…"));
  overviewData().then(([, reviews]) => {
    if (!panel.isConnected) return;
    panel.replaceChildren(el("h2", null, "Needs your attention"));
    if (!reviews.ok) {
      panel.append(el("p", { class: "small warn" }, "The review inbox could not be loaded."),
        el("button", { class: "quiet", onclick: () => { currentView = "reviews"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); } }, "Open reviews"));
      return;
    }
    const pending = reviews.data.items || [];
    if (!pending.length) { panel.remove(); return; }
    panel.append(el("p", { class: "small soft" }, `${pending.length} decision${pending.length === 1 ? "" : "s"} waiting for your attention.`),
      el("ul", { class: "attention-list" }, pending.slice(0, 3).map((review) =>
        el("li", null,
          el("div", null, el("strong", null, review.title || "Review requested"),
            el("span", { class: "small soft" }, `${human(review.review_type)} · ${review.task_id}`)),
          el("button", { class: "quiet", onclick: () => {
            taskId = review.task_id; currentView = "overview"; sessionStorage.setItem("probatum_task", taskId); load();
          } }, "Inspect")))));
    if (pending.length > 3) panel.append(el("p", { class: "small soft" }, `${pending.length - 3} more pending decision(s).`));
    panel.append(el("button", { class: "quiet", onclick: () => { currentView = "reviews"; taskId = ""; sessionStorage.removeItem("probatum_task"); load(); } }, "Open review inbox"));
  });
  return panel;
}


function recentTasks() {
  const panel = section("Recent tasks", el("p", { class: "small soft" }, "Loading your latest tasks…"));
  (async () => {
    // Fetch one extra row only to determine whether older tasks exist. Never render more than three here.
    const r = await api("/tasks?limit=4");
    if (!panel.isConnected) return;
    panel.replaceChildren(el("h2", null, "Recent tasks"));
    if (!r.ok) return panel.append(el("p", { class: "bad small" }, r.data.error || "Could not load tasks."));
    const items = Array.isArray(r.data.items) ? r.data.items : [];
    if (!items.length) return panel.append(el("p", { class: "soft small" }, "No tasks yet. Start with the form above."));
    const visible = items.slice(0, 3);
    panel.append(taskRows(visible));
    const note = items.length > 3
      ? "Showing your 3 most recent tasks."
      : `Showing ${visible.length} ${visible.length === 1 ? "saved task" : "saved tasks"}.`;
    panel.append(el("div", { class: "recent-tasks-footer" },
      el("span", { class: "small soft" }, note),
      el("button", { class: "quiet recent-tasks-link", onclick: () => {
        currentView = "tasks"; taskId = ""; sessionStorage.removeItem("probatum_task");
        load().then(() => { const main = $("#main"); if (main) main.focus(); });
      } }, "View all tasks →")));
  })();
  return panel;
}
function taskRows(items) {
  const list = el("div", { class: "task-list" });
  for (const task of items) list.append(el("button", { class: "task-row", onclick: () => {
    taskId = task.task_id || task.id; currentView = "overview"; sessionStorage.setItem("probatum_task", taskId); load();
  } }, el("span", null, el("strong", null, task.original_request || task.title || "Untitled task"),
    el("span", { class: "small soft" }, `${task.created_at ? new Date(task.created_at).toLocaleString() : "Saved task"} · ${human(task.state || "unknown")}`)),
    el("span", { class: `status-pill ${String(task.state || "").toLowerCase()}` }, human(task.state || "unknown"))));
  return list;
}
function tasksPage() {
  const panel = section("Task history", el("p", { class: "small soft" }, "Search and reopen any task saved to your account."));
  const search = el("input", { type: "search", placeholder: "Search task descriptions", "aria-label": "Search task history" });
  const state = el("select", null, ...["All statuses", "RUNNING", "QUEUED", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "VERIFIED_COMPLETE", "COMPLETE_WITH_LIMITATIONS", "PARTIAL", "REVIEW_REQUIRED", "BLOCKED", "FAILED"].map((v,i) => el("option", { value: i ? v : "" }, v.replaceAll("_", " "))));
  const results = el("div", { class: "task-list" }, el("p", { class: "small soft" }, "Loading tasks…"));
  let refreshSequence = 0, searchTimer = null;
  const refresh = async () => {
    const sequence = ++refreshSequence;
    const r = await api("/tasks?limit=100");
    if (!panel.isConnected || sequence !== refreshSequence) return;
    results.replaceChildren();
    if (!r.ok) return results.append(el("p", { class: "bad small" }, r.data.error || "Could not load task history."));
    const q = search.value.trim().toLowerCase(); const rows = (r.data.items || []).filter(t => (!state.value || t.state === state.value) && (!q || String(t.original_request || t.title || "").toLowerCase().includes(q)));
    if (!rows.length) return results.append(el("p", { class: "small soft" }, "No tasks match these filters."));
    results.append(taskRows(rows));
  };
  const scheduleSearch = () => { clearTimeout(searchTimer); searchTimer = setTimeout(refresh, 250); };
  search.addEventListener("input", scheduleSearch); state.addEventListener("change", refresh);
  panel.append(el("div", { class: "filter-row" }, search, state), results); refresh(); return panel;
}
function projectsPage() {
  const panel = section("Project libraries", el("p", { class: "small soft" }, "Manage source collections attached to an existing project reference. Open a library by its exact reference, add source files and manage access. Project creation and renaming are not currently available."));
  const ref = el("input", { type: "text", maxlength: 160, placeholder: "Project reference (letters, numbers, . _ : -)", "aria-label": "Project reference" });
  const file = el("input", { type: "file", accept: ".pdf,.docx,.pptx,.xlsx,.txt,.md,.csv,.json,.yaml,.py,.js,.ts,.html,.xml,.sql,.sh", "aria-label": "Source file" });
  const list = el("div", { class: "memory-list" });
  const members = el("div", { class: "memory-list" });
  const refresh = async () => {
    const key = ref.value.trim();
    if (!key) return say("Enter a project reference to open its library.");
    const [r, m] = await Promise.all([api(`/projects/${encodeURIComponent(key)}/sources`), api(`/projects/${encodeURIComponent(key)}/members`)]);
    list.replaceChildren(); members.replaceChildren();
    if (!r.ok) list.append(el("p", { class: "small bad" }, r.data.error || "Could not load project sources."));
    else if (!r.data.items?.length) list.append(el("p", { class: "small soft" }, "No sources saved under this project reference."));
    else for (const x of r.data.items) list.append(el("div", { class: "memory-item" }, el("div", null, el("strong", null, x.filename || x.name || x.source_id), el("p", { class: "small soft" }, `${x.kind || "source"} · ${x.extraction_status || x.status || "saved"} · ${x.created_at || ""}`)), el("span", { class: "small soft" }, x.source_id)));
    if (!m.ok) members.append(el("p", { class: "small soft" }, "Project membership could not be loaded for this account."));
    else if (!m.data.items?.length) members.append(el("p", { class: "small soft" }, "No additional project members."));
    else for (const person of m.data.items) members.append(el("div", { class: "memory-item" }, el("div", null, el("strong", null, person.email || person.user_id), el("p", { class: "small soft" }, `${person.role} · ${person.status || "ACTIVE"}`)), el("button", { class: "danger", onclick: async () => { if (!confirm(`Remove ${person.email || person.user_id} from this project?`)) return; const x = await api(`/projects/${encodeURIComponent(key)}/members/${encodeURIComponent(person.user_id)}`, "DELETE"); if (!x.ok) say(x.data.error || "Could not remove member."); await refresh(); } }, "Remove")));
  };
  const email = el("input", { type: "email", placeholder: "Existing account email", "aria-label": "Project member email" });
  const role = el("select", null, el("option", { value: "VIEWER" }, "Viewer"), el("option", { value: "EDITOR" }, "Editor"));
  panel.append(el("label", null, "Project reference"), ref, el("button", { class: "quiet", onclick: refresh }, "Open project"),
    el("h3", null, "Source library"), el("label", null, "Add a source file"), file,
    el("button", { onclick: async () => { if (!ref.value.trim() || !file.files?.[0]) return say("Enter a project reference and choose a file."); await uploadDocument(`/projects/${encodeURIComponent(ref.value.trim())}/sources/upload`, file.files[0], `project ${ref.value.trim()}`, false); await refresh(); } }, "Upload source"), list,
    el("h3", null, "Project access"), el("p", { class: "small soft" }, "Share this project library with an existing account. Project access is separate from workspace membership."), email, role,
    el("button", { class: "quiet", onclick: async () => { if (!ref.value.trim() || !email.value.trim()) return say("Enter the project reference and account email."); const x = await api(`/projects/${encodeURIComponent(ref.value.trim())}/members`, "POST", { email: email.value.trim(), role: role.value }); if (!x.ok) return say(x.data.error || x.data.detail || "Could not add project member."); email.value = ""; say("Project access granted."); await refresh(); } }, "Grant project access"), members);
  return panel;
}

function workspacePage() {
  const panel = section("Workspace administration", el("p", { class: "small soft" }, "Review the workspaces you belong to and manage membership where your role permits it."));
  (async () => {
    const response = await api("/tenants");
    if (!panel.isConnected) return;
    if (!response.ok) return panel.append(el("p", { class: "bad small" }, response.data.error || "Could not load workspaces."));
    const tenants = response.data.items || [];
    if (!tenants.length) return panel.append(el("p", { class: "small soft" }, "No workspace memberships are available for this account."));
    for (const tenant of tenants) {
      const id = tenant.tenant_id;
      const card = el("section", { class: "workspace-card" },
        el("div", { class: "workspace-heading" }, el("div", null, el("h3", null, tenant.display_name || id), el("p", { class: "small soft" }, `${tenant.role} · ${tenant.tenant_status} · joined ${tenant.joined_at || "date unavailable"}`)),
          el("span", { class: "status-pill" }, tenant.role)));
      const people = el("div", { class: "memory-list" });
      const events = el("details", null, el("summary", null, "Membership activity"), el("div", { class: "small soft" }, "Loading activity…"));
      const refreshMembers = async () => {
        const result = await api(`/tenants/${encodeURIComponent(id)}/members`);
        people.replaceChildren();
        if (!result.ok) return people.append(el("p", { class: "small soft" }, result.data.error || "Member list is restricted to workspace administrators."));
        if (!result.data.items?.length) return people.append(el("p", { class: "small soft" }, "No member records."));
        for (const person of result.data.items) {
          const actions = [];
          if (person.role !== "OWNER" && person.user_id !== (JSON.parse(sessionStorage.getItem("probatum_user") || "{}").id || "")) {
            if (tenant.role === "OWNER") {
              const select = el("select", null, ...["ADMIN", "MEMBER", "VIEWER"].map(v => el("option", { value: v, selected: person.role === v }, v)));
              actions.push(select, el("button", { class: "quiet", onclick: async () => { const x = await api(`/tenants/${encodeURIComponent(id)}/members/${encodeURIComponent(person.user_id)}`, "PATCH", { role: select.value }); if (!x.ok) say(x.data.error || "Role update failed."); await refreshMembers(); } }, "Save role"));
            }
            if (["OWNER", "ADMIN"].includes(tenant.role) && person.role !== "OWNER") actions.push(el("button", { class: "danger", onclick: async () => { if (!confirm(`Remove ${person.email} from this workspace? Their project memberships will also be revoked.`)) return; const x = await api(`/tenants/${encodeURIComponent(id)}/members/${encodeURIComponent(person.user_id)}`, "DELETE"); if (!x.ok) say(x.data.error || "Could not remove member."); await refreshMembers(); } }, "Remove"));
          }
          people.append(el("div", { class: "memory-item" }, el("div", null, el("strong", null, person.email || person.user_id), el("p", { class: "small soft" }, `${person.role} · ${person.status}`)), el("div", { class: "memory-actions" }, actions)));
        }
      };
      const inviteEmail = el("input", { type: "email", placeholder: "Email of an existing Probatum account", "aria-label": "Invite account email" });
      const inviteRole = el("select", null, el("option", { value: "MEMBER" }, "Member"), el("option", { value: "VIEWER" }, "Viewer"), ...(tenant.role === "OWNER" ? [el("option", { value: "ADMIN" }, "Admin")] : []));
      if (["OWNER", "ADMIN"].includes(tenant.role)) card.append(el("h3", null, "Add a member"), el("p", { class: "small soft" }, "The invited person must already have an active Probatum account."), inviteEmail, inviteRole,
        el("button", { class: "quiet", onclick: async () => { if (!inviteEmail.value.trim()) return say("Enter the account email."); const x = await api(`/tenants/${encodeURIComponent(id)}/members`, "POST", { email: inviteEmail.value.trim(), role: inviteRole.value }); if (!x.ok) return say(x.data.error || x.data.detail || "Could not add workspace member."); inviteEmail.value = ""; say("Workspace member added."); await refreshMembers(); } }, "Add workspace member"));
      card.append(el("h3", null, "Members"), people, events);
      events.addEventListener("toggle", async () => { if (!events.open || events.dataset.loaded) return; const result = await api(`/tenants/${encodeURIComponent(id)}/membership-events`); events.dataset.loaded = "1"; const body = events.querySelector("div"); body.textContent = result.ok && result.data.items.length ? result.data.items.map(e => `${e.event_type} · ${e.role || "—"} · ${new Date(e.created_at).toLocaleString()}`).join("\n") : (result.data.error || "No activity is available."); });
      panel.append(card); refreshMembers();
    }
    panel.append(el("p", { class: "notice small" }, "Workspace membership is managed here. The current task and usage APIs remain scoped according to the authenticated account; this screen does not switch tenant execution context."));
  })();
  return panel;
}

function usagePage() {
  const panel = section("Usage and limits", el("p", { class: "small soft" }, "Loading your usage…"));
  const names = { model_calls: ["AI requests", "Times a model was asked to work"], model_tokens: ["AI tokens", "Text read and written by models"],
    job_enqueues: ["Task runs", "Runs you have started"], storage_bytes: ["Storage", "Files and sources you have saved"] };
  const amount = (resource, n) => resource !== "storage_bytes" ? Number(n).toLocaleString()
    : n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.ceil(n / 1024)} KB`;
  (async () => {
    const [u, attribution] = await Promise.all([api("/usage"), api("/usage/attribution")]);
    if (!panel.isConnected) return;
    panel.replaceChildren(el("h2", null, "Usage and limits"));
    if (!u.ok) return panel.append(el("p", { class: "bad small" }, u.data.error || "Could not load usage."));
    const { counters = [], limits = [] } = u.data.owner || {};
    const cards = el("div", { class: "meter-grid" });
    for (const [resource, [title, detail]] of Object.entries(names)) {
      const rule = limits.find((x) => x.resource === resource);
      if (!rule) continue;
      const span = rule.window_seconds * 1000, start = Math.floor(Date.now() / span) * span;
      const row = counters.find((x) => x.resource === resource && Date.parse(x.window_start) === start) || {};
      const used = (resource === "storage_bytes" ? row.bytes_used : resource.endsWith("_cost") ? row.cost_units : row.count) || 0;
      const share = rule.limit ? Math.min(100, Math.round(used / rule.limit * 100)) : 100;
      const hours = Math.ceil((start + span - Date.now()) / 3600000);
      cards.append(el("div", { class: `meter-card${share >= 90 ? " high" : ""}` },
        el("strong", null, title), el("span", { class: "small soft" }, detail),
        el("span", { class: "meter-value" }, amount(resource, used)),
        el("progress", { max: 100, value: share, "aria-label": `${title}: ${share}% of limit used` }),
        el("span", { class: "small soft" }, `of ${amount(resource, rule.limit)} · resets within ${hours} h`)));
    }
    const usageItems = attribution.ok ? (attribution.data.items || []) : [];
    const inputTokens = usageItems.filter((x) => x.resource === "input_tokens").reduce((sum, x) => sum + Number(x.amount || 0), 0);
    const outputTokens = usageItems.filter((x) => x.resource === "output_tokens").reduce((sum, x) => sum + Number(x.amount || 0), 0);
    const cachedRows = usageItems.filter((x) => x.resource === "cached_input_tokens");
    const cacheWriteRows = usageItems.filter((x) => x.resource === "cache_write_tokens");
    const cachedInputTokens = cachedRows.reduce((sum, x) => sum + Number(x.amount || 0), 0);
    const cacheWriteTokens = cacheWriteRows.reduce((sum, x) => sum + Number(x.amount || 0), 0);
    cards.append(el("div", { class: "meter-card" },
      el("strong", null, "Input tokens"), el("span", { class: "small soft" }, "Tokens sent to models (provider-reported)"),
      el("span", { class: "meter-value" }, Number(inputTokens).toLocaleString())));
    cards.append(el("div", { class: "meter-card" },
      el("strong", null, "Output tokens"), el("span", { class: "small soft" }, "Tokens generated by models (provider-reported)"),
      el("span", { class: "meter-value" }, Number(outputTokens).toLocaleString())));
    cards.append(el("div", { class: "meter-card" },
      el("strong", null, "Cached input tokens"), el("span", { class: "small soft" }, "Input tokens reused by the provider; subset of input tokens"),
      el("span", { class: "meter-value" }, cachedRows.length ? Number(cachedInputTokens).toLocaleString() : "Not reported")));
    cards.append(el("div", { class: "meter-card" },
      el("strong", null, "Cache write tokens"), el("span", { class: "small soft" }, "Input tokens the provider stored for reuse"),
      el("span", { class: "meter-value" }, cacheWriteRows.length ? Number(cacheWriteTokens).toLocaleString() : "Not reported")));
    panel.append(cards);
    panel.append(el("p", { class: "small soft" }, "Input/output figures cover the most recent recorded model-usage entries and appear only when the provider reports this breakdown. Cached input is included within input tokens, not added to it. Prompt caching may reduce processing cost and latency, but it does not necessarily reduce tokens sent or provider TPM usage."));
  })();
  return panel;
}
function accountPage() {
  const panel = section("Account settings", el("p", { class: "small soft" }, "Loading account details…"));
  (async () => { const [me, tenants] = await Promise.all([api("/me"), api("/tenants")]); if (!panel.isConnected) return;
    panel.replaceChildren(el("h2", null, "Account settings"));
    if (me.ok) panel.append(el("div", { class: "settings-grid" }, el("div", null, el("span", { class: "small soft" }, "Email"), el("strong", null, me.data.email || "Legacy demo account")),
      el("div", null, el("span", { class: "small soft" }, "Account ID"), el("code", null, me.data.id || "—")),
      el("div", null, el("span", { class: "small soft" }, "Authentication"), el("strong", null, me.data.mode || "Account session"))));
    panel.append(el("h3", null, "Workspaces"));
    if (tenants.ok && tenants.data.items?.length) for (const t of tenants.data.items) panel.append(el("div", { class: "memory-item" }, el("div", null, el("strong", null, t.name || t.tenant_name || t.tenant_id), el("p", { class: "small soft" }, t.role || "Member"))));
    else panel.append(el("p", { class: "small soft" }, "No additional workspace memberships."));
    const current = el("input", { type: "password", autocomplete: "current-password", placeholder: "Current password" });
    const next = el("input", { type: "password", autocomplete: "new-password", placeholder: "New password (at least 12 characters)" });
    const change = el("button", { onclick: async () => {
      if (!current.value || next.value.length < 12) return say("Enter your current password and a new password of at least 12 characters.");
      const r = await api("/auth/password", "POST", { current_password: current.value, new_password: next.value });
      if (!r.ok) return say(r.data.error || r.data.detail || "Password could not be changed.");
      token = ""; taskId = ""; sessionStorage.removeItem("probatum_token"); sessionStorage.removeItem("probatum_user"); sessionStorage.removeItem("probatum_task");
      say("Password changed. All sessions were revoked; sign in again with your new password."); await load();
    } }, "Change password");
    const recoveryPassword = el("input", { type: "password", autocomplete: "current-password", placeholder: "Current password to rotate recovery codes" });
    const recoveryOutput = el("pre", { class: "recovery-codes", hidden: true });
    const rotate = el("button", { class: "quiet", onclick: async () => {
      if (!recoveryPassword.value) return say("Enter your current password first.");
      const r = await api("/auth/recovery-codes/rotate", "POST", { current_password: recoveryPassword.value });
      if (!r.ok) return say(r.data.error || r.data.detail || "Recovery codes could not be rotated.");
      recoveryOutput.hidden = false; recoveryOutput.textContent = (r.data.recovery_codes || []).join("\n") + "\n\n" + (r.data.notice || "Store these codes securely. They are shown once.");
    } }, "Generate new recovery codes");
    panel.append(el("h3", null, "Password"), el("p", { class: "small soft" }, "Changing your password revokes all active sessions. You will need to sign in again."), current, next, change,
      el("h3", null, "Recovery codes"), el("p", { class: "small soft" }, "Rotating recovery codes invalidates the previous set. The new codes are shown once; store them securely."), recoveryPassword, rotate, recoveryOutput);
  })(); return panel;
}

async function showSessions() {
  const main = $("#main");
  const old = $("#session-management");
  if (old) { old.remove(); return; }
  const response = await api("/auth/sessions");
  if (!response.ok) return say(response.data.error || "Could not load account sessions.");
  const data = response.data;
  const panel = section("Account sessions");
  panel.id = "session-management";
  const active = (data.items || []).filter((item) => item.active);
  if (!active.length) panel.append(el("p", { class: "small soft" }, "There are no active sessions."));
  for (const item of active) {
    const current = item.session_id === data.current_session_id;
    const details = el("div", { class: "session-item" },
      el("div", null, el("strong", null, current ? "This device" : "Other device"),
        el("p", { class: "small soft" }, `Created ${new Date(item.created_at).toLocaleString()} · Last active ${new Date(item.last_seen_at || item.created_at).toLocaleString()} · Expires ${new Date(item.expires_at).toLocaleString()}`)),
      current ? el("span", { class: "small soft" }, "Current") : el("button", { class: "danger", onclick: async () => {
        const result = await api(`/auth/sessions/${encodeURIComponent(item.session_id)}`, "DELETE");
        if (!result.ok) say(result.data.error || "Could not revoke this session.");
        else say("Session revoked.");
        await showSessions();
      } }, "Revoke"));
    panel.append(details);
  }
  panel.append(el("button", { class: "danger", onclick: async () => {
    if (!confirm("Sign out every active device, including this one?")) return;
    const result = await api("/auth/logout-all", "POST", {});
    if (!result.ok) return say(result.data.error || "Could not revoke all sessions.");
    token = ""; taskId = "";
    sessionStorage.removeItem("probatum_token"); sessionStorage.removeItem("probatum_user"); sessionStorage.removeItem("probatum_task");
    say("All sessions were revoked. Sign in again to continue.");
    await load();
  } }, "Sign out all devices"));
  main.append(panel);
}

async function logout() {
  if (token) await api("/auth/logout", "POST", {});
  token = ""; taskId = "";
  sessionStorage.removeItem("probatum_token"); sessionStorage.removeItem("probatum_user"); sessionStorage.removeItem("probatum_task");
  await load();
}

function startForm() {
  const a = el("textarea", { id: "req", rows: 5, maxlength: 8000, required: true,
    placeholder: "For example: Compare three project-management tools for a small remote team. Explain the trade-offs and cite reliable sources." });
  const count = el("p", { class: "small soft character-count", "aria-live": "polite" }, "0 / 8,000 characters");
  let submitting = false;
  const submit = el("button", { class: "primary-action", disabled: true, onclick: async () => {
    if (!a.value.trim()) return say("Describe what you want Probatum to accomplish first.");
    if (submitting) return;
    submitting = true; submit.disabled = true; submit.textContent = "Creating your task…";
    try { await act("/tasks", { text: a.value.trim() }); }
    finally { submitting = false; if (submit.isConnected) { submit.textContent = "Create task and review intent"; submit.disabled = !a.value.trim(); } }
  } }, "Create task and review intent");
  const update = () => { count.textContent = `${a.value.length.toLocaleString()} / 8,000 characters`; submit.disabled = !a.value.trim() || submitting; };
  a.addEventListener("input", update);
  const examples = [
    "Compare two project-management tools for a 12-person remote team. Explain trade-offs, costs and the evidence behind each recommendation.",
    "Review this Python project for security, reliability and maintainability risks. Prioritise findings and cite the exact files or lines supporting them.",
    "Analyse this spreadsheet, identify missing or unusual values, and explain what the data can and cannot support."
  ];
  const examplesPanel = el("div", { class: "prompt-examples" },
    el("span", { class: "small soft" }, "Need a starting point?"),
    ...examples.map((example, i) => el("button", { type: "button", class: "example-chip", onclick: () => {
      a.value = example; update(); a.focus();
    } }, ["Compare options", "Review software", "Analyse data"][i])));
  const panel = section("Start a task",
    el("p", { class: "soft" }, "Describe what you need in your own words. Probatum will fill in sensible details and only ask when an essential decision cannot be safely inferred."),
    el("label", { for: "req", class: "soft small" }, "What should Probatum accomplish?"), a, count,
    el("div", { class: "task-form-actions" }, submit, el("span", { class: "small soft" }, "You'll review the intent before execution.")),
    examplesPanel,
    el("p", { class: "small soft" }, "You do not need to write a perfect prompt or answer a long questionnaire. You can add documents and other context in the next step."));
  panel.classList.add("start-form");
  return panel;
}

function intent(t) {
  const c = t.contract, ask = Array.isArray(c.decision_critical_unknowns) ? c.decision_critical_unknowns : [];
  const editing = ["INTENT_DRAFTED", "CLARIFICATION_REQUIRED"].includes(t.state);
  const unapplied = editing && (t.answers || []).length > (c.clarification_answers || []).length;
  const limits = [["Must keep", c.must_preserve], ["Must not", c.prohibited_actions], ["Deliverables", c.required_deliverables],
    ["Checks expected", c.verification_expectations], ["Constraints", Object.entries(c.constraints || {}).map(([k, v]) => `${k}: ${JSON.stringify(v)}`)]];
  const content = [
    el("div", { class: "intent-version" },
      el("strong", null, `Draft version ${c.version}`),
      el("span", { class: "small soft" }, c.intent_status === "CONFIRMED" ? "Confirmed" : "Ready for your review")),
    el("p", { class: "small soft" }, "Here is what Probatum understood. You can confirm it as-is or correct anything important."),
    el("h3", null, "Desired outcome"), el("p", null, c.desired_outcome),
    el("p", { class: "small soft" }, "What a successful result includes"),
    el("ul", null, c.acceptance_criteria.map((x) => el("li", null, x.text))),
    c.permitted_assumptions.length ? [el("p", { class: "small soft" }, "Sensible defaults Probatum will use"),
      el("ul", null, c.permitted_assumptions.map((x) => el("li", null, x)))] : null,
    limits.filter(([, items]) => items?.length).map(([name, items]) => [el("p", { class: "small soft" }, name + ":"),
      el("ul", null, items.map((x) => el("li", null, x)))]),
    c.required_approvals?.length ? [el("p", { class: "small soft" }, "Approvals that may be required"),
      el("ul", null, c.required_approvals.map((x) => el("li", null, x)))] : null,
    c.authorized_tools?.length ? [el("p", { class: "small soft" }, "Tools included in this draft"),
      el("ul", null, c.authorized_tools.map((x) => el("li", null, x)))] : null
  ];

  if (unapplied) {
    content.push(el("div", { class: "warn", role: "status" },
      "Your response is saved. Probatum just needs to apply it to the task before you continue."),
      el("button", { class: "primary-action", onclick: () => act(`/tasks/${t.task_id}/retry`) }, "Continue with my response"));
  } else if (editing && ask.length) {
    const answer = el("textarea", { id: "ans", rows: 2, required: true,
      placeholder: "Type a short answer. You can include a correction too.", "aria-label": "Answer the important question" });
    content.push(el("div", { class: "intent-question", role: "group", "aria-labelledby": "intent-question-title" },
      el("p", { class: "eyebrow", id: "intent-question-title" }, "One important detail"),
      el("p", { class: "intent-question-text" }, ask[0]),
      el("p", { class: "small soft" }, "Probatum only asks when this detail could materially change the result and cannot be safely inferred."),
      answer,
      el("button", { class: "primary-action", onclick: () => answer.value.trim()
        ? act(`/tasks/${t.task_id}/answers`, { text: answer.value.trim() })
        : say("Add a short answer to continue.") }, "Continue")));
  } else if (editing) {
    const correction = el("textarea", { id: "intent-correction", rows: 2,
      placeholder: "Tell Probatum what to change (optional).", "aria-label": "Optional correction" });
    content.push(el("details", { class: "task-history-detail intent-correction" },
      el("summary", null, "Make a correction (optional)"),
      correction,
      el("button", { class: "quiet", onclick: () => correction.value.trim()
        ? act(`/tasks/${t.task_id}/answers`, { text: correction.value.trim() })
        : say("Enter the correction first.") }, "Apply correction")),
      el("button", { class: "primary-action", onclick: () => act(`/tasks/${t.task_id}/confirm`, { version: t.version }) },
        "Confirm and continue"),
      el("p", { class: "small soft" }, "Probatum has enough information to proceed using the assumptions shown above. You can review the exact task interpretation before confirming."));
  } else {
    content.push(el("p", { class: "ok small" }, "You confirmed this task interpretation."));
  }
  return section("Review your task", ...content);
}

function contextForm(t) {
  const base = `/tasks/${t.task_id}/context`;
  const files = el("input", { type: "file", id: "context-files", multiple: true,
    accept: ".pdf,.docx,.pptx,.xlsx,.txt,.text,.md,.markdown,.csv,.tsv,.json,.jsonl,.yaml,.yml,.py,.js,.ts,.tsx,.jsx,.html,.htm,.xml,.toml,.ini,.sql,.sh,.css,.java,.go,.rs,.rb",
    "aria-label": "Choose documents to add" });
  const projectSelect = el("select", { id: "context-project", disabled: true, "aria-label": "Choose an existing project" },
    el("option", { value: "" }, "Loading your projects…"));
  const projectHint = el("p", { class: "small soft", "aria-live": "polite" }, "Checking which project libraries you can access…");
  const fileHint = el("p", { class: "small soft" }, "You can choose more than one file. Probatum will extract the information and flag anything it cannot read.");
  const researchHint = el("p", { class: "small soft" }, "Probatum will decide what to search for from your confirmed task. It will only search public websites after you approve access.");
  const remember = el("input", { type: "checkbox", id: "include-preferences" });
  const rememberScoped = el("input", { type: "checkbox", id: "include-scoped-memory" });
  const projectMemoryRef = el("input", { type: "text", id: "project-memory-ref", maxlength: 160,
    placeholder: "Project memory reference" });
  const workflowMemoryRef = el("input", { type: "text", id: "workflow-memory-ref", maxlength: 160,
    placeholder: "Workflow memory reference" });
  const historyTaskRefs = el("input", { type: "text", id: "history-task-refs", maxlength: 1000,
    placeholder: "Exact task IDs, separated by commas" });
  const missing = el("textarea", { id: "context-missing", rows: 2, maxlength: 2000,
    placeholder: "For example, a specific report or data source you know should be included." });
  const searchText = el("input", { type: "text", id: "manual-context-search", maxlength: 1000,
    placeholder: "Search public websites for a specific topic" });
  const pageUrl = el("input", { type: "url", id: "manual-context-url", placeholder: "https://example.com/page" });
  const grants = t.tool_grants || [];
  let hasSearchGrant = grants.some((g) => g.status === "GRANTED" && g.tool_id === "web_search" && new Date(g.expires_at) > new Date());
  let hasFetchGrant = grants.some((g) => g.status === "GRANTED" && g.tool_id === "web_fetch" && new Date(g.expires_at) > new Date());

  const queryForTask = () => {
    const contract = t.contract || {};
    const criteria = (contract.acceptance_criteria || []).map((x) => x.text).filter(Boolean);
    return [contract.desired_outcome, ...(criteria), t.original_request].filter(Boolean).join("\n").slice(0, 8000)
      || String(t.original_request || "Relevant project information").slice(0, 8000);
  };
  const loadProjects = async () => {
    const result = await api("/projects");
    projectSelect.replaceChildren(el("option", { value: "" }, "Choose a project"));
    if (!result.ok) {
      projectSelect.disabled = true;
      projectHint.textContent = "Saved projects could not be loaded. You can still upload files or continue without them.";
      return;
    }
    const projects = result.data.items || [];
    const usable = projects.filter((p) => Number(p.usable_source_count || 0) > 0);
    for (const project of usable) {
      projectSelect.append(el("option", { value: project.project_ref },
        `${project.project_ref} · ${project.usable_source_count} usable document(s)`));
    }
    projectSelect.disabled = !usable.length;
    projectHint.textContent = usable.length
      ? `${usable.length} project library/libraries available. Probatum will select information relevant to this task.`
      : "You don't have any project libraries with readable documents yet. You can add documents to this task instead.";
  };
  const uploadSelected = async () => {
    const selected = Array.from(files.files || []);
    if (!selected.length) return say("Choose at least one file first.");
    const outcomes = [];
    for (const file of selected) outcomes.push({ file: file.name, result: await uploadDocument(base + "/upload", file, "this task", false) });
    files.value = "";
    await load();
    const failed = outcomes.filter((item) => !item.result?.ok);
    const ocrFailed = outcomes.filter((item) => item.result?.ocrResult && !item.result.ocrResult.ok);
    const added = outcomes.length - failed.length;
    if (failed.length) say(`${added} of ${outcomes.length} file(s) added. Could not add: ${failed.map((item) => item.file).join(", ")}. ${failed[0].result.error}`);
    else if (ocrFailed.length) say(`${added} file(s) added, but text recognition failed for: ${ocrFailed.map((item) => item.file).join(", ")}. The original files are still saved; review the extraction status before continuing.`);
    else say(`${added} file(s) added. Probatum will use the readable content and flag any extraction limitations.`);
  };
  const saveToProject = async () => {
    if (!projectSelect.value) return say("Choose a project first.");
    const selected = Array.from(files.files || []);
    if (!selected.length) return say("Choose one or more files above first.");
    const outcomes = [];
    for (const file of selected) outcomes.push({ file: file.name, result: await uploadDocument(`/projects/${encodeURIComponent(projectSelect.value)}/sources/upload`,
      file, `project ${projectSelect.value}`, false) });
    files.value = "";
    await loadProjects();
    const failed = outcomes.filter((item) => !item.result?.ok);
    const saved = outcomes.length - failed.length;
    say(failed.length ? `${saved} of ${outcomes.length} file(s) saved to ${projectSelect.value}. Could not save: ${failed.map((item) => item.file).join(", ")}. ${failed[0].result.error}`
      : `Saved ${saved} file(s) to ${projectSelect.value}.`);
  };
  const retrieveHistory = async () => {
    const refs = historyTaskRefs.value.split(/[;,]/).map((value) => value.trim()).filter(Boolean);
    if (!refs.length) return say("Enter at least one previous task ID.");
    if (refs.length > 10) return say("Choose no more than 10 previous tasks.");
    const result = await api(base + "/retrieve", "POST", {
      query: queryForTask(), limit: 12, include_task_sources: true,
      task_refs: refs, project_ref: null
    });
    if (!result.ok) return say(result.data.error || result.data.detail || "Could not search those previous tasks.");
    const imported = (result.data.import?.imported || []).filter((item) => item.added).length;
    say(imported ? `Added ${imported} relevant source(s) from the selected previous tasks.`
      : "No additional relevant sources were found in those previous tasks.");
    await load();
  };
  const retrieveProject = async () => {
    if (!projectSelect.value) return say("Choose a project first.");
    say("Finding the project information most relevant to this task…");
    const result = await api(base + "/retrieve", "POST", {
      query: queryForTask(), limit: 12, include_task_sources: true,
      project_ref: projectSelect.value, task_refs: []
    });
    if (!result.ok) return say(result.data.error || result.data.detail || "Could not add project information.");
    const imported = (result.data.import?.imported || []).filter((item) => item.added).length;
    const returned = (result.data.items || []).length;
    say(imported
      ? `Added ${imported} relevant document(s) from ${projectSelect.value}. You can review them below.`
      : returned
        ? `Probatum found ${returned} possible source(s), but none needed to be added again. Your current task already contains the matching information.`
        : `No readable project documents matched this task in ${projectSelect.value}. You can choose another project or upload a document.`);
    await load();
  };
  const ensureSearchPermission = async (reason) => {
    if (hasSearchGrant) return true;
    const accepted = confirm("Allow Probatum to search public websites for this task? It will use search queries based on your task. It will not read private files or saved memory through web search. This task-specific permission expires after 30 days and can be revoked.");
    if (!accepted) return false;
    const grant = await api(`/tasks/${t.task_id}/tool-grants`, "POST", {
      tool_id: "web_search", scopes: ["web_search:read"], confirm: true, reason
    });
    if (!grant.ok) {
      say(grant.data.error || grant.data.detail || "Could not authorize public web search.");
      return false;
    }
    hasSearchGrant = true;
    return true;
  };
  const runResearch = async () => {
    if (!await ensureSearchPermission("User explicitly allowed bounded public web research for this task.")) return;
    await act(base + "/research", undefined, "POST", "Probatum is researching public sources relevant to your task…");
  };
  const manualSearch = async () => {
    if (!searchText.value.trim()) return say("Enter a topic to search for.");
    if (!await ensureSearchPermission("User authorized public web search for a manually supplied query.")) return;
    await act(base + "/search", { text: searchText.value.trim() }, "POST", "Searching public websites…");
  };
  const manualFetch = async () => {
    if (!pageUrl.value.trim()) return say("Enter a public webpage URL first.");
    if (!hasFetchGrant) {
      const accepted = confirm("Allow Probatum to retrieve this public webpage for this task? Only the URL you provide will be retrieved. This task-specific permission expires after 30 days and can be revoked.");
      if (!accepted) return;
      const grant = await api(`/tasks/${t.task_id}/tool-grants`, "POST", {
        tool_id: "web_fetch", scopes: ["web_fetch:read"], confirm: true,
        reason: "User explicitly authorized retrieval of a specific public webpage for this task."
      });
      if (!grant.ok) return say(grant.data.error || grant.data.detail || "Could not authorize webpage retrieval.");
      hasFetchGrant = true;
    }
    await act(base + "/fetch", { text: pageUrl.value.trim() }, "POST", "Retrieving the webpage…");
  };
  const finish = async () => {
    const hasSources = (t.sources || []).some((source) => source.extraction_status !== "REVOKED");
    const missingItems = missing.value.split(/[;\n]/).map((value) => value.trim()).filter(Boolean).slice(0, 10);
    const refs = {};
    if (rememberScoped.checked && projectMemoryRef.value.trim()) refs.PROJECT = projectMemoryRef.value.trim();
    if (rememberScoped.checked && workflowMemoryRef.value.trim()) refs.WORKFLOW = workflowMemoryRef.value.trim();
    const scopes = rememberScoped.checked
      ? ["USER", ...(refs.PROJECT ? ["PROJECT"] : []), ...(refs.WORKFLOW ? ["WORKFLOW"] : [])]
      : ["USER"];
    if (rememberScoped.checked && scopes.length === 1)
      return say("Add a project or workflow memory reference, or turn off that optional setting.");
    await act(base + "/finalize", {
      missing: missingItems,
      include_memory: remember.checked || rememberScoped.checked,
      memory_scopes: scopes,
      memory_scope_refs: refs,
      without_sources: !hasSources
    });
  };

  const sourceCount = (t.sources || []).filter((source) => source.extraction_status !== "REVOKED").length;
  const sourceSummary = sourceCount
    ? el("div", { class: "context-source-summary" },
        el("span", { class: "context-source-count" }, String(sourceCount)),
        el("div", null, el("strong", null, `${sourceCount} source item(s) added`),
          el("p", { class: "small soft" }, "Probatum will check whether they cover the task requirements before execution.")))
    : el("p", { class: "small soft" }, "No extra information added yet. That's okay — Probatum will check whether the task needs any sources.");

  const advanced = el("details", { class: "task-history-detail context-advanced" },
    el("summary", null, "More options (optional)"),
    el("p", { class: "small soft" }, "These controls are for cases where you want to guide source selection more precisely. Most tasks do not need them."),
    el("h3", null, "Save selected files to the chosen project"),
    el("button", { class: "quiet", onclick: saveToProject }, "Save files to project library"),
    el("h3", null, "Reuse information from previous tasks"),
    el("p", { class: "small soft" }, "Only the task IDs you enter will be searched. Probatum does not search your task history automatically."),
    historyTaskRefs, el("button", { class: "quiet", onclick: retrieveHistory }, "Find relevant information in selected tasks"),
    el("h3", null, "Search for a specific topic"), searchText,
    el("button", { class: "quiet", onclick: manualSearch }, "Search public websites"),
    el("h3", null, "Add a specific public webpage"), pageUrl,
    el("button", { class: "quiet", onclick: manualFetch }, "Retrieve this webpage"),
    el("h3", null, "Tell Probatum about a missing source"), missing,
    el("label", { class: "checkline" }, remember, "Include relevant saved preferences (optional)"),
    el("label", { class: "checkline" }, rememberScoped, "Also include project/workflow memory (advanced)"),
    el("p", { class: "small soft" }, "Project/workflow memory is optional. Enter a scope reference only when you know you need it; nothing is included unless you enable the setting above."),
    el("label", { for: "project-memory-ref", class: "small" }, "Project memory reference"), projectMemoryRef,
    el("label", { for: "workflow-memory-ref", class: "small" }, "Workflow memory reference"), workflowMemoryRef,
    t.sources?.length ? el("details", { class: "task-history-detail" },
      el("summary", null, "Review or remove added sources"), sourceManager(t)) : null,
    grants.some((g) => g.status === "GRANTED") ? el("p", { class: "small soft" },
      "External permissions can be revoked from the task's permission details.") : null);

  const panel = section("Prepare your information",
    el("p", { class: "soft" }, "Add anything that may help Probatum complete the task. You don't need to configure retrieval, extraction or memory settings — Probatum will handle the preparation and tell you if something important is missing."),
    el("div", { class: "context-choice-grid" },
      el("article", { class: "context-choice" },
        el("div", { class: "context-choice-icon", "aria-hidden": "true" }, "↥"),
        el("h3", null, "Add documents"),
        el("p", { class: "small soft" }, "Upload reports, spreadsheets, PDFs, notes or project files."),
        files, fileHint,
        el("button", { class: "primary-action", onclick: uploadSelected }, "Add selected files")),
      el("article", { class: "context-choice" },
        el("div", { class: "context-choice-icon", "aria-hidden": "true" }, "▣"),
        el("h3", null, "Use a saved project"),
        el("p", { class: "small soft" }, "Probatum will find the documents most relevant to this task."),
        projectSelect, projectHint,
        el("button", { class: "quiet", disabled: true, onclick: retrieveProject }, "Use relevant project information")),
      el("article", { class: "context-choice" },
        el("div", { class: "context-choice-icon", "aria-hidden": "true" }, "⌕"),
        el("h3", null, "Research online"),
        el("p", { class: "small soft" }, "Ask Probatum to find relevant public information."),
        researchHint,
        el("button", { class: "quiet", onclick: runResearch }, hasSearchGrant ? "Research public sources" : "Let Probatum research"))),
    el("div", { class: "context-progress" }, sourceSummary,
      sourceCount ? null : el("p", { class: "small soft" }, "You can also continue without additional documents. The context check will tell you whether any are necessary.")),
    advanced,
    el("button", { class: "primary-action context-finish", onclick: finish },
      sourceCount ? "Check information and continue" : "Continue without extra documents"),
    el("p", { class: "small soft" }, "Nothing runs until you confirm the information check. Probatum will not claim that source contents are true just because they were uploaded or retrieved."));

  const projectButton = panel.querySelector(".context-choice:nth-child(2) button");
  projectSelect.addEventListener("change", () => { projectButton.disabled = !projectSelect.value; });
  loadProjects();
  return panel;
}

function sourceManager(t) {
  const rows = t.sources.map((source) => {
    const revoked = source.extraction_status === "REVOKED";
    return el("li", { class: "source-row" },
      el("span", null, el("code", null, source.ref), ` — ${source.kind}, ${source.extraction_status}`,
        source.metadata?.page_number ? ` (PDF page ${source.metadata.page_number}/${source.metadata.total_pages})` : ""),
      revoked ? el("span", { class: "small soft" }, " Content removed; hash retained for audit.") :
        el("button", { class: "danger", onclick: async () => {
          const note = prompt("This removes the source and recursively redacts copies imported into other tasks. Existing generated reports remain historical. Why are you revoking it?", "I no longer authorize this source to be retained or reused.");
          if (note === null) return;
          const result = await api(`/tasks/${t.task_id}/context/sources/${source.source_id}`, "DELETE", { reason: note });
          if (!result.ok) return say(result.data.error || "Source revocation failed.");
          say(`Source revoked. ${result.data.derived_copy_count || 0} derived historical copy/copies were redacted. Existing outputs are retained as historical artifacts and may need reassessment.`);
          await load();
        } }, "Revoke and redact copies"));
  });
  return section("Saved source management",
    el("p", { class: "small soft" }, "Revoking a source removes its text from this task and recursively redacts explicit task-history copies in other tasks. Existing generated artifacts are retained as historical records and are flagged for reassessment."),
    el("ul", { class: "small sources" }, rows));
}

function sourceFreshness(source) {
  const meta = source.metadata || {};
  const published = source.published_at || meta.published_at;
  const retrieved = source.retrieved_at || meta.retrieved_at;
  const date = published || retrieved || source.created_at;
  if (!date) return "Freshness unknown — no source date was supplied.";
  const parsed = Date.parse(date);
  if (!Number.isFinite(parsed)) return `Source date recorded: ${date}`;
  const ageDays = Math.max(0, Math.floor((Date.now() - parsed) / 86400000));
  return `${published ? "Published" : "Retrieved/recorded"} ${new Date(parsed).toLocaleDateString()} · ${ageDays} day(s) old`;
}

function extractionGuidance(status) {
  const guidance = {
    OK: "Text extracted and available to context preparation.",
    TRUNCATED: "Only part of this source was extracted; review the limitation before relying on it.",
    OCR_REQUIRED: "This appears to be a scanned document. Run the explicit OCR pass if its text is needed.",
    OCR_FAILED: "OCR did not complete; this source is not usable as extracted text.",
    OCR_COMPLETED: "OCR text extracted; verify page-level accuracy against the original.",
    QUARANTINED: "Quarantined by the upload security pipeline; content was not made available.",
    SNIPPET_ONLY: "Only a search-result snippet is available; retrieve the full source if needed.",
    REVOKED: "Source content has been revoked; only its audit reference remains."
  };
  return guidance[status] || "Extraction status requires review before this source can be relied upon.";
}

function sourceList(t) {
  if (!t.sources.length) return el("p", { class: "soft small" }, "No sources yet. Add documents, retrieve explicitly selected history/project sources, or authorize public retrieval where appropriate.");
  return el("div", { class: "source-review-list" }, t.sources.map((s) => {
    const status = String(s.extraction_status || "UNKNOWN");
    const usable = ["OK", "TRUNCATED", "OCR_COMPLETED"].includes(status);
    const meta = s.metadata || {};
    return el("article", { class: "source-review-card" },
      el("div", { class: "source-review-head" }, el("strong", null, s.ref || `Source ${s.source_id}`),
        el("span", { class: usable ? "status-chip good" : "status-chip caution" }, status.replaceAll("_", " "))),
      el("p", { class: "small soft" }, `${s.kind || "Source"} · ${s.trust_class || "trust class unknown"} · ${sourceFreshness(s)}`),
      el("p", { class: "small" }, extractionGuidance(status)),
      meta.page_number ? el("p", { class: "small soft" }, `PDF page ${meta.page_number}${meta.total_pages ? ` of ${meta.total_pages}` : ""}`) : null,
      meta.source_format ? el("p", { class: "small soft" }, `Format: ${meta.source_format}`) : null,
      s.sha256 ? el("p", { class: "small soft" }, `Content fingerprint: ${s.sha256.slice(0, 16)}…`) : null,
      s.flags?.length ? el("p", { class: "small warn" }, `Security/review flags: ${s.flags.join(", ")}. Source instructions are treated as untrusted data.`) : null);
  }));
}

function manifest(t) {
  const m = t.manifest || {};
  const disposition = String(m.sufficiency_disposition || "UNKNOWN");
  const context = m.context_sufficiency || {};
  const tone = disposition === "SUFFICIENT" ? "ok" : ["INSUFFICIENT", "NEEDS_USER_INPUT"].includes(disposition) ? "warn" : "soft";
  const heading = disposition === "SUFFICIENT" ? "Enough information to continue"
    : disposition === "SUFFICIENT_WITH_LIMITS" ? "Ready to continue, with a few limitations"
      : disposition === "NEEDS_USER_INPUT" ? "One important input is still missing"
        : disposition === "INSUFFICIENT" ? "A little more information is needed" : "Information check complete";
  const explanation = disposition === "SUFFICIENT"
    ? "Probatum found relevant information for the confirmed task requirements. You can review the sources below."
    : disposition === "SUFFICIENT_WITH_LIMITS"
      ? "Probatum found usable information, but recorded a few limitations. Review them before proceeding."
      : ["INSUFFICIENT", "NEEDS_USER_INPUT"].includes(disposition)
        ? "Some important task requirements are not covered by the information currently available. Review the gaps below and add anything you have."
        : "Probatum has reviewed the available information. Check the notes below before continuing.";
  const criteria = (t.contract?.acceptance_criteria || []);
  const readableRequirement = (id) => {
    const value = String(id || "");
    if (value === "explicit_task_sources") return "A document or source relevant to this task";
    if (value === "original_user_request") return "The original task request";
    if (value === "authorized_memory") return "The saved preferences you selected";
    if (value.startsWith("intent:")) {
      const criterion = criteria.find((item) => String(item.id) === value.slice("intent:".length));
      return criterion?.text || "Information for one of the confirmed task requirements";
    }
    if (value.startsWith("capability:")) {
      const key = value.split(":").slice(2).join(":").replaceAll("_", " ");
      return key ? `Information needed to ${key}` : "Information needed for the selected task operation";
    }
    if (value.startsWith("skill:")) return `Information required by the selected workflow: ${value.slice(6).replaceAll("_", " ")}`;
    return value.replaceAll("_", " ").replaceAll(":", " — ");
  };
  const missing = (context.missing_mandatory_context_requirements || []).map(readableRequirement);
  const semantic = m.semantic_assessment || {};
  const mappings = (context.context_planning?.requirement_mappings || m.requirement_mappings || []).map((x) =>
    el("li", null, `${x.requirement_id}: ${String(x.status || "unknown").toLowerCase().replaceAll("_", " ")}${x.mandatory ? " · required" : " · optional"}`));
  const technicalRows = (semantic.assessments || []).map((x) => el("li", null,
    `${x.criterion_id}: ${String(x.status || "unknown").toLowerCase().replaceAll("_", " ")} — ${(x.source_ids || []).length} source(s). ${x.rationale || "No rationale supplied."}`));
  return section("Information check",
    el("h3", { class: tone }, heading),
    el("p", { class: "small soft" }, explanation),
    missing.length ? [el("h3", null, "What is missing"), el("ul", { class: "small" }, missing.map((item) => el("li", null, item)))] : null,
    m.limitations?.length ? [el("h3", null, "Things to be aware of"), el("ul", { class: "small" }, m.limitations.map((item) => el("li", null, item)))] : null,
    el("p", { class: "small soft" }, "This assessment checks whether available context appears relevant and sufficient for the confirmed requirements. It does not establish that source claims are true."),
    el("details", { class: "task-history-detail" },
      el("summary", null, "Technical context assessment"),
      context.recommendation ? el("p", { class: "small" }, `Recommendation: ${String(context.recommendation).replaceAll("_", " ").toLowerCase()}`) : null,
      mappings.length ? [el("h3", null, "Requirement coverage"), el("ul", { class: "small" }, mappings)] : null,
      semantic.status ? [el("h3", null, "Source relevance assessment"),
        el("p", { class: "small soft" }, `${semantic.status.toLowerCase().replaceAll("_", " ")} (${semantic.method || "method not recorded"}). This is a relevance assessment, not proof of truth.`),
        technicalRows.length ? el("ul", { class: "small" }, technicalRows) : null] : null),
    disposition === "INSUFFICIENT" ? el("p", { class: "warn small" }, "Execution is not ready. Add or correct sources, then run the information check again.") : null);
}

function runForm(t) {
  const demo = el("select", { id: "demo" }, el("option", { value: "" }, "None"),
    el("option", { value: "unsupported_claim" }, "Add one unsupported claim"), el("option", { value: "source_unavailable" }, "Treat the first source as unavailable"));
  return section("Run", el("p", { class: "small soft" }, "It will research, write, then check its own work with a separate reviewer."),
    el("p", null, el("label", { for: "demo" }, "Demo fault, added on purpose to test the checks: "), demo),
    el("button", { onclick: () => act(`/tasks/${t.task_id}/run`, { demo_fault: demo.value || null }) }, "Run the task"));
}

const STAGE = { WAITING_FOR_REVIEW: "Paused at a saved checkpoint.",
  ASSEMBLED: "The draft is complete. Probatum is checking it.", ASSURING: "Probatum is checking the result.", REPAIR_PENDING: "Probatum is correcting an issue and will check the result again." };

function reviewPanel(t) {
  const reviews = t.reviews || [];
  const cards = reviews.map((review) => {
    const snapshot = review.snapshot || {};
    const planNodes = snapshot.plan?.nodes || snapshot.checkpoint_display || snapshot.checkpoint?.nodes || [];
    const assuranceArtifacts = snapshot.assurance_checkpoint?.artifacts || [];
    const pending = review.status === "PENDING";
    const planApproval = review.review_type === "PLAN_APPROVAL";
    const executionPause = review.review_type === "EXECUTION_INTERVENTION";
    const assurancePause = review.review_type === "ASSURANCE_INTERVENTION";
    const deliverableReview = review.review_type === "DELIVERABLE_REVIEW";
    const heading = planApproval ? "Approve the proposed work"
      : executionPause ? "Continue from this checkpoint?"
        : assurancePause ? "Continue the quality checks?"
          : deliverableReview ? "Review the completed result" : "Review requested";
    const explanation = planApproval
      ? "Approval allows Probatum to start the exact plan shown here. Nothing in this approval authorises actions or permissions that are not already in the confirmed task."
      : executionPause
        ? "The work completed so far has been saved. Continuing resumes the same plan from this checkpoint; rejecting stops this run."
        : assurancePause
          ? "The completed checks and their results have been saved. Continuing resumes the remaining checks; rejecting stops this run."
          : deliverableReview
            ? "Record whether you have reviewed this deliverable. This review record does not independently verify the truth of every claim."
            : review.instructions;
    const approvalReasons = (snapshot.required_approvals || []).map((item) => String(item).replaceAll("_", " "));
    const planSteps = planNodes.length ? el("ol", { class: "review-steps" }, planNodes.map((node, index) => {
      const name = node.description || node.label || human(node.capability_id || node.agent || node.id || `Step ${index + 1}`);
      const stateLabel = human(node.status || "PENDING");
      return el("li", null, el("strong", null, name), el("span", { class: "small soft" }, stateLabel));
    })) : null;
    const technicalSummary = planApproval
      ? `Plan ${snapshot.plan?.plan_id || "not recorded"} · ${planNodes.length} step(s) · snapshot ${review.snapshot_sha256}`
      : executionPause
        ? `Completed: ${(snapshot.completed_nodes || []).length} · remaining: ${(snapshot.pending_nodes || []).length} · checkpoint ${snapshot.checkpoint?.sha256 || review.snapshot_sha256}`
        : assurancePause
          ? `Stage: ${snapshot.assurance_checkpoint?.stage || "not recorded"} · saved artifacts: ${assuranceArtifacts.length} · checkpoint ${snapshot.assurance_checkpoint?.sha256 || review.snapshot_sha256}`
          : `Snapshot SHA-256: ${review.snapshot_sha256}`;
    const technicalDetails = el("details", { class: "review-technical" },
      el("summary", null, "Inspect technical details"),
      el("p", { class: "small soft" }, technicalSummary),
      planNodes.length ? el("ol", { class: "nodes" }, planNodes.map((node) => el("li", null,
        el("strong", null, node.id || "unnamed step"),
        ` — ${node.capability_id || node.agent || "capability not named"} · ${node.status || "PENDING"}`,
        node.attempts ? ` · attempts: ${node.attempts}` : "",
        node.artifact_id ? ` · artifact: ${node.artifact_id}` : "",
        node.depends_on?.length ? ` · depends on: ${node.depends_on.join(", ")}` : " · no prerequisites"))) : null,
      assuranceArtifacts.length ? el("ul", { class: "sources" }, assuranceArtifacts.map((artifact) => el("li", null,
        `${artifact.node_id || "artifact"} · ${artifact.kind || "unknown kind"} · v${artifact.version || "?"} · SHA-256: ${artifact.sha256 || "unavailable"}`))) : null,
      review.comment ? el("p", { class: "small" }, `Reviewer note: ${review.comment}`) : null);
    const actions = pending ? el("div", { class: "row review-actions" },
      el("button", { class: "primary-action", onclick: () => act(`/reviews/${review.id}/decision`, {
        expected_version: review.version, decision: "APPROVE",
        comment: planApproval ? "Approved the proposed plan." : executionPause || assurancePause ? "Approved continuation from the saved checkpoint." : "Reviewed and accepted this review record."
      }) }, planApproval ? "Approve plan and start" : executionPause || assurancePause ? "Continue task" : "Mark as reviewed"),
      el("button", { class: "danger", onclick: () => {
        const note = prompt(planApproval
          ? "What needs to change before this plan can be approved? The current run will stop."
          : executionPause || assurancePause
            ? "Why should this run stop? Your note will be saved with the review."
            : "What should be changed or reconsidered?", "");
        if (note === null) return;
        if (!note.trim()) return say("Add a short reason so Probatum knows what needs attention.");
        act(`/reviews/${review.id}/decision`, { expected_version: review.version, decision: "REJECT", comment: note.trim() });
      } }, planApproval || executionPause || assurancePause ? "Stop this run" : "Flag for changes")) :
      el("p", { class: "small soft" }, `This review was ${human(review.status)}${review.resolved_at ? ` on ${new Date(review.resolved_at).toLocaleString()}` : ""}.`);
    return el("article", { class: "memory-item review-card" },
      el("div", { class: "review-card-copy" },
        el("strong", null, heading),
        el("p", { class: "small soft" }, explanation),
        approvalReasons.length ? [el("p", { class: "small" }, "Approval requested for:"),
          el("ul", { class: "small" }, approvalReasons.map((item) => el("li", null, item)))] : null,
        planSteps ? [el("p", { class: "small" }, "Proposed steps"), planSteps] : null,
        !pending ? el("p", { class: "small soft" }, `${human(review.review_type)} · ${human(review.status)} · version ${review.version}`) : null,
        technicalDetails),
      actions);
  });
  const hasOutput = t.artifacts.some((a) => a.node_id === "assurance_record");
  const outputReviewExists = reviews.some((r) => r.review_type === "DELIVERABLE_REVIEW");
  return section("Decisions and reviews",
    reviews.length ? cards : el("p", { class: "small soft" }, "No decisions or reviews are waiting for you."),
    hasOutput && !outputReviewExists ? el("button", { class: "quiet", onclick: () => act(`/tasks/${t.task_id}/reviews`, {
      title: "Review completed deliverable",
      instructions: (() => {
        const R = t.artifacts.find((a) => a.node_id === "assurance_record")?.content || {};
        return R.evidence_reconciliation?.status === "REVIEW_RECOMMENDED"
          ? "Inspect the source claims and quoted passages in the cross-source reconciliation. Decide whether the candidate differences reflect a real contradiction or different scope. This review is not independent factual verification."
          : "Check the delivered artifact against the confirmed intent and record whether it is acceptable.";
      })() }) }, "Request human review of this deliverable") : null,
    t.approval_rejection ? el("p", { class: "bad small" }, "This run was stopped because the plan was rejected: " + (t.approval_rejection.comment || "No reason was provided.")) : null);
}

function progress(t) {
  const nodes = t.plan?.nodes || [];
  const completed = nodes.filter((node) => node.status === "SUCCEEDED").length;
  const inProgress = nodes.find((node) => node.status === "RUNNING");
  const waiting = nodes.find((node) => ["WAITING_FOR_INPUT", "WAITING_FOR_APPROVAL"].includes(node.status));
  const failed = nodes.find((node) => ["FAILED_RETRYABLE", "FAILED_FINAL"].includes(node.status));
  const stateLabels = {
    SUCCEEDED: "Completed", RUNNING: "In progress", FAILED_RETRYABLE: "Needs another attempt",
    FAILED_FINAL: "Could not complete", WAITING_FOR_INPUT: "Needs your input",
    WAITING_FOR_APPROVAL: "Needs approval", PENDING: "Up next", READY: "Ready",
    SKIPPED: "Not needed", CANCELLED: "Stopped"
  };
  const items = nodes.map((node, index) => {
    const title = node.description || node.label || human(node.capability_id || node.agent || `Step ${index + 1}`);
    const detail = node.error ? el("details", { class: "step-diagnostic" },
      el("summary", null, "What happened?"), el("p", { class: "small soft" }, node.error)) : null;
    const request = node.user_question || node.input_request || node.question;
    const requestPanel = node.status === "WAITING_FOR_INPUT" && request
      ? el("p", { class: "small needs-input-copy" }, String(request)) : null;
    const recovery = node.dependency_recovery ? el("p", { class: "small soft" },
      `${(node.dependency_recovery.preserved_successful_node_ids || []).length} completed step(s) will be kept while this part is retried.`) : null;
    return el("li", { class: `execution-step ${node.status || "PENDING"}` },
      el("div", { class: "execution-step-heading" }, el("strong", null, title),
        el("span", { class: "step-status" }, stateLabels[node.status] || human(node.status || "PENDING"))),
      requestPanel, recovery, detail);
  });
  const paused = ["COMPILED", "PLANNED", "PLAN_VALIDATED", "RUNNING", "PAUSED_RETRYABLE", "WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL", "ASSEMBLED", "ASSURING", "REPAIR_PENDING"].includes(t.state) && !t.active;
  const family = t.plan.task_family ? `Task family: ${human(t.plan.task_family)} · Planner: ${human(t.plan.planning_mode || "unknown")}.` : "";
  const forecast = t.plan?.model_budget_forecast || {};
  const modelUsage = t.model_usage || {};
  const usagePanel = forecast.expected_remaining_model_calls != null ? el("details", { class: "task-history-detail model-usage-estimate" },
    el("summary", null, `AI usage estimate · about ${Number(forecast.expected_remaining_model_calls || 0)} more requests`),
    el("p", { class: "small soft" }, `Estimated additional input: ${Number(forecast.expected_remaining_input_tokens || 0).toLocaleString()} tokens · output: ${Number(forecast.expected_remaining_output_tokens || 0).toLocaleString()} tokens. These are rough estimates; actual usage depends on the task and provider.`),
    el("p", { class: "small soft" }, `Recorded so far: ${Number(modelUsage.model_calls || 0).toLocaleString()} requests · ${Number(modelUsage.input_tokens || 0).toLocaleString()} reported input tokens · ${Number(modelUsage.output_tokens || 0).toLocaleString()} reported output tokens.`),
    forecast.budget_status === "MAY_EXCEED_CONFIGURED_CEILING" ? el("p", { class: "small warn" }, "This task may need more model capacity than the current task limit allows. Required checks will not be skipped to fit the limit.") : null,
    el("p", { class: "small soft" }, "Provider-reported token totals take precedence. Where providers do not report usage, Probatum uses a rough character-based estimate.")) : null;
  const planningReason = t.plan.planning_reason ? el("p", { class: "small soft" }, t.plan.planning_reason) : null;
  const fallback = t.plan.planner?.fallback_reason ? el("p", { class: "small warn" }, `Planner fallback: ${t.plan.planner.fallback_reason}`) : null;
  const intelligence = t.plan.workflow_intelligence || {};
  const assurance = intelligence.assurance || {};
  const complexity = intelligence.complexity || {};
  const execution = intelligence.execution || {};
  const scheduler = t.plan.last_scheduling_decision || {};
  const policyPanel = intelligence.resolved ? el("div", { class: "small" },
    el("p", { class: "soft" }, `Assurance: ${human(assurance.effective_profile || "unknown")} · workflow: ${complexity.node_count || 0} steps · configured parallelism: ${execution.max_parallel_nodes || 1}.`),
    (intelligence.signals || []).length ? el("ul", { class: "small" }, intelligence.signals.map((signal) =>
      el("li", null, `${human(signal.code)}${signal.evidence ? ` — ${JSON.stringify(signal.evidence)}` : ""}`)))
      : el("p", { class: "soft" }, "No escalation signals were identified; the task-family assurance level is retained."),
    scheduler.status ? el("p", { class: "soft" }, `Latest scheduler decision: ${human(scheduler.mode)} · selected ${(scheduler.selected_node_ids || []).length} step(s).`) : null,
    el("p", { class: "soft" }, "These settings guide execution and checks; they do not establish factual correctness.")) : null;
  const diagnostics = el("details", { class: "task-history-detail execution-diagnostics" },
    el("summary", null, "Technical execution details"),
    family ? el("p", { class: "small soft" }, family) : null, planningReason, fallback, policyPanel,
    nodes.length ? el("ol", { class: "small nodes" }, nodes.map((node) => el("li", null,
      `${node.id || "step"} · ${node.capability_id || "capability not named"} · ${node.status || "PENDING"}`,
      node.attempts ? ` · attempts: ${node.attempts}` : "",
      node.dependency_recovery ? el("p", { class: "small soft" },
        `Recovery: ${human(node.dependency_recovery.recommended_strategy)} · preserved completed branches: ${(node.dependency_recovery.preserved_successful_node_ids || []).length}`) : null))) : null);
  const title = failed ? "Probatum is recovering a step" : waiting ? "Waiting for your input" : inProgress ? "Working on this step" : "Task progress";
  return section("Progress",
    el("div", { class: "execution-progress-summary" },
      el("strong", null, title),
      el("p", { class: "small soft" }, `${completed} of ${nodes.length} steps completed. ${t.active ? "Probatum is working; no action is needed right now." : "Your completed work is saved."}`)),
    usagePanel,
    el("ol", { class: "execution-steps" }, items),
    STAGE[t.state] ? el("p", { class: "small soft" }, STAGE[t.state]) : null,
    paused ? [
      ["WAITING_FOR_USER", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "WAITING_FOR_EXTERNAL"].includes(t.state)
        ? null
        : el("div", { class: "execution-resume" },
          el("p", { class: "small soft" }, t.assurance_error ? `The task paused because: ${t.assurance_error}` : "Probatum saved the completed work and can continue from the last safe checkpoint."),
          el("button", { class: "primary-action", onclick: () => act(`/tasks/${t.task_id}/run`, {}, "POST", "Resuming from the saved checkpoint…") }, "Resume task"))
    ] : null,
    diagnostics);
}

function skillPanel(t) {
  const k = t.workflow;
  if (!k) {
    const n = el("input", { type: "text", id: "sname", placeholder: "Name (optional)" });
    return section("Reuse this", el("p", { class: "small soft" }, "Turn this run into a reusable workflow. It stays a draft until it passes its tests and you approve it."), n,
      el("button", { onclick: () => act(`/tasks/${t.task_id}/skill`, { name: n.value.trim() || null }) }, "Save as a reusable workflow"));
  }
  const neg = el("input", { type: "text", id: "neg" }), req = el("textarea", { id: "newreq", rows: 3 });
  const mark = { PASS: ["ok", "pass"], FAIL: ["bad", "fail"], UNKNOWN: ["warn", "not run"] };
  const ready = k.status === "REVIEW_REQUIRED" && k.validation.result === "PASS";
  return section("Reusable workflow: " + k.name,
    el("p", { class: k.status === "APPROVED" ? "ok" : "warn" }, human(k.status) + (k.active ? " (tests running)" : "")),
    el("p", { class: "small soft" }, `Family: ${human(k.task_family || "research report")} · family version ${k.task_family_version || "legacy"} · workflow v${k.version}.`),
    el("p", { class: "small soft" }, "Steps: " + k.steps.join(" → ") + ". Permissions: " + (k.tool_permissions.join(", ") || "none") + "."),
    el("ul", { class: "small" }, k.validation.checks.map((c) => { const [cls, w] = mark[c.pass_state]; return el("li", null, el("span", { class: cls }, w), ` — ${human(c.check_id)}: ${c.message}`); })),
    k.tests ? [el("p", { class: "small soft" }, "Test results (models: " + (k.tests.producer || "?") + " / reviewer " + (k.tests.evaluator || "?") + ")"),
      el("ul", { class: "small" }, k.tests.results.map((r) => el("li", { class: r.passed ? "ok" : "bad" }, `${human(r.case)}: ${r.passed ? "passed" : "failed"} — ${r.detail}`)))] : null,
    k.status !== "APPROVED" ? [el("label", { for: "neg", class: "small" }, "A request this workflow should NOT handle"), neg,
      el("button", { class: "quiet", onclick: () => neg.value.trim() ? act(`/skills/${k.id}/negatives`, { text: neg.value }) : say("Type an example first.") }, "Add example"),
      el("button", { disabled: k.active, onclick: () => act(`/skills/${k.id}/tests`) }, "Run tests"),
      el("button", { disabled: !ready, onclick: () => act(`/skills/${k.id}/approve`) }, "Approve")]
      : [el("label", { for: "newreq" }, "Run it on a new request"), req,
        el("button", { onclick: () => req.value.trim() ? act(`/skills/${k.id}/invoke`, { text: req.value }) : say("Write a request first.") }, "Run workflow")]);
}

function reviewQueue() {
  const panel = section("Pending review inbox", el("p", { class: "small soft" },
    "Plan approvals and deliverable reviews from your tasks. Open a task to inspect its exact snapshot before deciding."));
  const list = el("div", { class: "memory-list" }, el("p", { class: "small soft" }, "Loading pending reviews…"));
  panel.append(list);
  (async () => {
    const r = await api("/reviews?status=PENDING"); list.replaceChildren();
    if (!r.ok) return list.append(el("p", { class: "small bad" }, r.data.error || "Unable to load pending reviews."));
    if (!r.data.items?.length) return list.append(el("p", { class: "small soft" }, "No pending human reviews."));
    for (const review of r.data.items) {
      list.append(el("div", { class: "memory-item" },
        el("div", null, el("strong", null, review.title),
          el("p", { class: "small soft" }, `${human(review.review_type)} · task ${review.task_id} · created ${review.created_at}`),
          el("p", { class: "small" }, review.instructions)),
        el("button", { class: "quiet", onclick: () => {
          taskId = review.task_id; currentView = "overview"; sessionStorage.setItem("probatum_task", taskId); load();
        } }, "Open task and inspect review")));
    }
  })();
  return panel;
}

function workflowLibrary() {
  const panel = section("Reusable workflows", el("p", { class: "small soft" }, "Approved workflows are reusable, version-pinned execution graphs. Draft workflows remain unavailable until their tests pass and you approve them."));
  const list = el("div", { class: "memory-list" }, el("p", { class: "small soft" }, "Loading workflows…"));
  panel.append(list);
  (async () => {
    const r = await api("/skills"); list.replaceChildren();
    if (!r.ok || !r.data.items?.length) return list.append(el("p", { class: "small soft" }, "No reusable workflows yet. Complete a task and save it as a workflow."));
    for (const skill of r.data.items) {
      const card = el("div", { class: "memory-item" },
        el("div", null, el("strong", null, skill.name),
          el("p", { class: "small soft" }, `v${skill.version} · ${human(skill.task_family || "research report")} · ${skill.status.toLowerCase().replaceAll("_", " ")}`),
          el("p", { class: "small" }, skill.description || "Reusable workflow")),
        el("div", { class: "memory-actions" },
          el("button", { class: "quiet", onclick: async () => {
            const detail = await api(`/skills/${skill.id}`);
            if (!detail.ok) return say(detail.data.error || "Could not inspect workflow.");
            const d = detail.data; const info = [
              `Version: ${d.version}`, `Status: ${human(d.status)}`, `Family: ${human(d.task_family || "unknown")}`,
              `Permissions: ${(d.tool_permissions || []).join(", ") || "None"}`,
              `Steps: ${(d.steps || []).join(" → ") || "Not listed"}`,
              `Validation: ${d.validation?.result || "Not available"}`,
              `Test cases: ${d.tests?.results?.length ?? 0}`
            ].join("\n");
            alert(`${d.name || skill.name}\n\n${info}\n\nApproved versions are immutable.`);
          } }, "Inspect"),
          skill.status === "APPROVED" ? (() => {
            const request = el("textarea", { rows: 2, maxlength: 8000, "aria-label": `New request for ${skill.name}`, placeholder: "Enter the new inputs for this workflow run" });
            const run = el("button", { disabled: true, onclick: () => request.value.trim() ? act(`/skills/${skill.id}/invoke`, { text: request.value.trim() }) : say("Enter new inputs before running this workflow.") }, "Run with these inputs");
            request.addEventListener("input", () => { run.disabled = !request.value.trim(); });
            return el("div", { class: "workflow-invoke" }, request, run);
          })() : el("span", { class: "small soft" }, "Not approved"),
          el("button", { class: "quiet", onclick: async () => {
            const versions = await api(`/skills/${skill.id}/versions`);
            if (!versions.ok) return say(versions.data.error || "Could not load version history.");
            alert("Version history\n\n" + versions.data.items.map(v => `v${v.version} · ${v.status} · ${v.manifest_sha256}`).join("\n"));
          } }, "Version history"),
          skill.status === "APPROVED" ? el("button", { class: "quiet", onclick: () => {
            if (confirm("Deprecate this workflow? It will no longer be available for new runs.")) act(`/skills/${skill.id}/lifecycle/deprecate`);
          } }, "Deprecate") : null,
          skill.status === "APPROVED" ? el("button", { class: "quiet", onclick: () => {
            if (confirm("Revoke this workflow? New invocations will be blocked.")) act(`/skills/${skill.id}/lifecycle/revoke`);
          } }, "Revoke") : null,
          ["APPROVED", "DEPRECATED"].includes(skill.status) ? el("button", { class: "quiet", onclick: () => act(`/skills/${skill.id}/versions`) }, "Create draft version") : null));
      list.append(card);
    }
  })();
  return panel;
}

function memoryPanel() {
  const label = el("input", { type: "text", maxlength: 120, placeholder: "Memory title" });
  const content = el("textarea", { rows: 3, maxlength: 20000, placeholder: "A preference or project fact to remember" });
  const scope = el("select", null, el("option", { value: "USER" }, "User preference"),
    el("option", { value: "PROJECT" }, "Project context"), el("option", { value: "WORKFLOW" }, "Workflow context"));
  const scopeRef = el("input", { type: "text", maxlength: 160, placeholder: "Required for project/workflow memory" });
  const ttl = el("input", { type: "number", min: 1, max: 3650, placeholder: "Optional freshness period in days" });
  const filter = el("select", null, el("option", { value: "ALL" }, "All scopes"),
    el("option", { value: "USER" }, "User preferences"), el("option", { value: "PROJECT" }, "Project context"),
    el("option", { value: "WORKFLOW" }, "Workflow context"));
  const query = el("input", { type: "search", maxlength: 8000, placeholder: "Find relevant memories" });
  const items = el("div", { class: "memory-list" }, el("p", { class: "small soft" }, "Loading saved memory…"));
  const searchResults = el("div", { class: "memory-list" });
  const conflicts = el("div", { class: "memory-list" });
  const refresh = async () => {
    const selected = filter.value;
    const r = await api(`/memory?include_stale=true${selected !== "ALL" ? `&scope=${encodeURIComponent(selected)}` : ""}`);
    items.replaceChildren();
    if (!r.ok) return items.append(el("p", { class: "small bad" }, r.data.error || "Could not load memory."));
    if (!r.data.items?.length) return items.append(el("p", { class: "small soft" }, "No memories in this scope."));
    for (const m of r.data.items) {
      const provenance = m.provenance || {};
      const sourceSummary = [provenance.origin, provenance.source_task_id && `Task ${provenance.source_task_id}`,
        provenance.source_hash && `Source hash ${provenance.source_hash}`, provenance.captured_at && `Captured ${provenance.captured_at}`]
        .filter(Boolean).join(" · ") || "No additional provenance recorded";
      const actions = [
        el("button", { class: "quiet", onclick: async () => {
          const nextLabel = prompt("Correct memory title:", m.label); if (nextLabel === null) return;
          const nextContent = prompt("Correct memory content:", m.content); if (nextContent === null) return;
          if (!nextLabel.trim() || !nextContent.trim()) return say("Title and content cannot be empty.");
          const updated = await api(`/memory/${m.id}`, "PATCH", { label: nextLabel.trim(), content: nextContent.trim() });
          if (!updated.ok) return say(updated.data.error || "Memory correction failed.");
          say("Memory corrected. Its provenance now records the user edit."); await refresh();
        } }, "Correct"),
        el("button", { class: "quiet", onclick: async () => { const x = await api(`/memory/${m.id}`, "PATCH", { status: "STALE" }); if (!x.ok) return say(x.data.error || "Could not mark stale."); await refresh(); } }, "Mark stale"),
        el("button", { class: "quiet", onclick: async () => { const x = await api(`/memory/${m.id}`, "PATCH", { status: "DISPUTED" }); if (!x.ok) return say(x.data.error || "Could not mark disputed."); await refresh(); } }, "Mark disputed"),
        el("button", { class: "quiet", onclick: async () => { const x = await api(`/memory/${m.id}/revalidate`, "POST", {}); if (!x.ok) return say(x.data.error || "Revalidation failed."); await refresh(); } }, "Revalidate"),
        el("button", { class: "danger", onclick: async () => { if (!confirm(`Permanently delete “${m.label}”? Its stored search vectors and conflict projections will also be deleted.`)) return; const x = await api(`/memory/${m.id}`, "DELETE"); if (!x.ok) return say(x.data.error || "Memory deletion failed."); say("Memory and supported derived search records deleted."); await refresh(); await refreshConflicts(); } }, "Delete")
      ];
      const freshness = m.freshness_ttl_days ? ` · revalidate every ${m.freshness_ttl_days} days` : "";
      items.append(el("div", { class: "memory-item" }, el("div", { class: "memory-copy" },
        el("strong", null, m.label), el("p", { class: "small soft" }, `${m.scope.toLowerCase()}${m.scope_ref ? " · " + m.scope_ref : ""} · ${m.status.toLowerCase()}${freshness} · ${(m.tags || []).join(", ")}`),
        el("p", { class: "small" }, m.content),
        el("details", { class: "small artifact-provenance" }, el("summary", null, "Provenance and verification"),
          el("p", null, sourceSummary), el("p", null, `Content SHA-256: ${m.content_sha256 || "not supplied"}`),
          el("p", null, `Last verified: ${m.last_verified_at || "not recorded"} · Version ${m.version ?? "unknown"}`),
          el("p", null, `Confidence: ${provenance.confidence_class || (provenance.user_confirmed ? "USER_CONFIRMED" : "not classified")}`))),
        el("div", { class: "memory-actions" }, ...actions)));
    }
  };
  const searchMemories = async () => {
    if (!query.value.trim()) return say("Enter a search query.");
    const requestedScope = scope.value;
    if (requestedScope !== "USER" && !scopeRef.value.trim()) return say("Project/workflow search requires the exact scope reference.");
    const body = { query: query.value.trim(), limit: 10, scopes: [requestedScope],
      scope_refs: requestedScope === "USER" ? {} : { [requestedScope]: scopeRef.value.trim() } };
    const r = await api("/memory/search", "POST", body);
    searchResults.replaceChildren();
    if (!r.ok) return searchResults.append(el("p", { class: "small bad" }, r.data.error || "Memory search failed."));
    searchResults.append(el("p", { class: "small soft" }, `Method: ${r.data.retrieval_method}. ${(r.data.limitations || []).join(" ")}`));
    for (const m of r.data.items || []) searchResults.append(el("div", { class: "memory-item" },
      el("div", null, el("strong", null, m.label), el("p", { class: "small" }, m.content),
        el("p", { class: "small soft" }, `Score ${m.retrieval_score} · ${m.retrieval_method} · conflict ${m.conflict_status}`))));
    if (!r.data.items?.length) searchResults.append(el("p", { class: "small soft" }, "No sufficiently relevant memories found."));
  };
  const refreshConflicts = async () => {
    const r = await api("/memory/conflicts"); conflicts.replaceChildren();
    if (!r.ok) return conflicts.append(el("p", { class: "small bad" }, r.data.error || "Could not load conflict reviews."));
    if (!r.data.items?.length) return conflicts.append(el("p", { class: "small soft" }, "No unresolved memory conflicts."));
    for (const c of r.data.items) {
      const resolve = async (resolution) => { const x = await api(`/memory/conflicts/${c.id}/resolve`, "POST", { resolution }); if (!x.ok) return say(x.data.error || "Conflict resolution failed."); await refreshConflicts(); await refresh(); };
      conflicts.append(el("div", { class: "memory-item" }, el("div", null,
        el("strong", null, `${c.status.replaceAll("_", " ")}: ${c.new_memory.label}`),
        el("p", { class: "small" }, `New: ${c.new_memory.content}`), el("p", { class: "small" }, `Existing: ${c.existing_memory.content}`),
        el("p", { class: "small soft" }, c.rationale)), el("div", { class: "memory-actions" },
        el("button", { class: "quiet", onclick: () => resolve("KEEP_NEW") }, "Keep new"),
        el("button", { class: "quiet", onclick: () => resolve("KEEP_EXISTING") }, "Keep existing"),
        el("button", { class: "quiet", onclick: () => resolve("KEEP_BOTH") }, "Keep both"),
        el("button", { class: "quiet", onclick: () => resolve("DISMISS") }, "Dismiss"))));
    }
  };
  const panel = section("Memory centre",
    el("p", { class: "small soft" }, "Saved memory is account-scoped and is only included in a task when you explicitly opt in. Review scope, freshness and provenance before relying on a memory."),
    el("label", null, "Title"), label, el("label", null, "Remember"), content,
    el("label", null, "Scope"), scope, el("label", null, "Scope reference (required for project/workflow memory)"), scopeRef,
    el("label", null, "Freshness period (days; optional)"), ttl,
    el("button", { onclick: async () => {
      if (!label.value.trim() || !content.value.trim()) return say("Enter a title and memory first.");
      if (scope.value !== "USER" && !scopeRef.value.trim()) return say("Project/workflow memory requires a scope reference.");
      const r = await api("/memory", "POST", { label: label.value, content: content.value, scope: scope.value,
        scope_ref: scope.value === "USER" ? null : scopeRef.value.trim(), tags: [], freshness_ttl_days: ttl.value ? Number(ttl.value) : null });
      if (!r.ok) return say(r.data.error || "Memory could not be saved.");
      label.value = ""; content.value = ""; ttl.value = ""; say("Memory saved."); await refresh(); await refreshConflicts();
    } }, "Save memory"),
    el("h3", null, "Search memory"), el("div", { class: "inline-form" }, query, el("button", { onclick: searchMemories }, "Search")), searchResults,
    el("h3", null, "Potential contradictions"), el("p", { class: "small soft" }, "Similarity candidates are not confirmed contradictions. Resolve them explicitly when they appear."), conflicts,
    el("h3", null, "Saved memories"), el("label", null, "Filter by scope"), filter,
    el("button", { class: "quiet", onclick: refresh }, "Refresh memories"), items);
  filter.addEventListener("change", refresh);
  refresh(); refreshConflicts();
  return panel;
}

const TONE = {
  VERIFIED_COMPLETE: "ok",
  COMPLETE_WITH_LIMITATIONS: "warn",
  PARTIAL: "warn",
  REVIEW_REQUIRED: "warn",
  BLOCKED: "bad",
  FAILED: "bad",
  CANCELLED: "muted"
};
const RESULT_STATUS = {
  VERIFIED_COMPLETE: {
    label: "Required checks passed",
    explanation: "Probatum created the requested deliverable and all required checks passed. These checks are an assessment of the saved work, not a guarantee that every claim is true."
  },
  COMPLETE_WITH_LIMITATIONS: {
    label: "Completed with limitations",
    explanation: "Probatum created the deliverable, but some limitations remain. Review the notes below before relying on the affected parts."
  },
  PARTIAL: {
    label: "Partially complete",
    explanation: "Probatum produced part of the requested work, but one or more requirements were not met. Review what is missing before using the result."
  },
  REVIEW_REQUIRED: {
    label: "Needs review",
    explanation: "A deliverable is available, but one or more required checks failed or could not be completed. Review the issues below before relying on it."
  },
  BLOCKED: {
    label: "Could not proceed",
    explanation: "Probatum could not proceed because a required condition was not satisfied. Any content shown below may be incomplete."
  },
  FAILED: {
    label: "Not completed",
    explanation: "Probatum could not complete this task. Any saved output shown below may be incomplete."
  },
  CANCELLED: {
    label: "Cancelled",
    explanation: "This task was cancelled. Any saved output shown below may be incomplete."
  }
};
const GATE_EXPLANATIONS = {
  quotes: "Some source quotations could not be confirmed against the saved text.",
  citations: "Some claims may not have complete source citations.",
  claim_support: "Some claims may not be fully supported by their cited sources.",
  review: "The review found issues that need attention.",
  alignment: "The result may not fully address the confirmed request.",
  execution_audit: "The execution integrity check did not pass.",
  blind: "The independent review did not pass or could not be completed.",
  evidence_reconciliation: "Some sources may disagree or could not be fully compared.",
  claim_uncertainty: "Some claims have unresolved evidence or uncertainty.",
  literal_fidelity: "The transformed content may not fully preserve the original wording.",
  semantic_fidelity: "The transformed content may not fully preserve the original meaning.",
  data_integrity: "The data integrity check found an issue.",
  narrative_review: "The generated explanation needs further review.",
  supported_scope: "Some content may be outside the information supported by the supplied material.",
  plan_structure: "The proposed plan did not pass its structure check.",
  plan_only_boundary: "The plan-only boundary check did not pass.",
  intent_alignment: "The result may not fully match the confirmed request."
};
const human = (x) => String(x ?? "unknown").toLowerCase().replaceAll("_", " ");
const countLabel = (count, singular, plural = `${singular}s`) => `${count} ${count === 1 ? singular : plural}`;

function result(t) {
  const assuranceArtifact = (t.artifacts || []).find((a) => a.node_id === "assurance_record") || null;
  const R = assuranceArtifact?.content || {};
  const evidence = R.evidence || {};
  const verified = evidence.verified || [];
  const byId = Object.fromEntries(verified.map((f) => [f.id, f]));
  const worst = {};
  for (const statement of (evidence.statements || [])) for (const citation of (statement.cites || [])) {
    const rank = { SUPPORTED: 0, INSUFFICIENT: 1, NOT_SUPPORTED: 2 };
    if (!(citation in worst) || (rank[statement.verdict] ?? 1) > (rank[worst[citation]] ?? 1)) worst[citation] = statement.verdict;
  }
  const checks = R.checks_run || [];
  const requirements = R.requirements || [];
  const rejected = evidence.rejected || [];
  const limitations = R.limitations || [];
  const recovery = R.recovery || [];
  const reconciliation = R.evidence_reconciliation || null;
  const deliverable = typeof R.deliverable?.markdown === "string" ? R.deliverable.markdown : "";
  const hasDeliverable = !!deliverable.trim();
  const removed = R.first_draft_markdown ? R.first_draft_markdown.split("\n").filter((line) => line.trim() && !deliverable.includes(line)) : [];
  const deliverableArtifact = (t.artifacts || []).find((a) => a.node_id === "deliverable") || (t.artifacts || []).find((a) => a.node_id === "final_output") || null;
  const artifactMeta = deliverableArtifact || assuranceArtifact || {};
  const passed = checks.filter((check) => check.result === "PASS").length;
  const status = String(R.final_status || t.outcome || "UNKNOWN").toUpperCase();
  const statusInfo = RESULT_STATUS[status] || {
    label: "Status unavailable",
    explanation: "Probatum saved a result record, but its overall status could not be identified. Review the details before relying on this work."
  };
  const statusClass = TONE[status] || "muted";
  const requiredGates = new Set(R.required_gates || []);
  const failedChecks = checks.filter((check) => check.result !== "PASS" &&
    (requiredGates.size ? requiredGates.has(check.gate) : status !== "VERIFIED_COMPLETE"));
  const checkNotes = failedChecks.map((check) => GATE_EXPLANATIONS[check.gate] ||
    `The ${human(check.gate)} check did not pass or could not be completed.`);
  const criterionNotes = requirements
    .filter((requirement) => !["PASS", "MET", "SATISFIED"].includes(String(requirement.disposition || "").toUpperCase()))
    .map((requirement) => requirement.text ? `Not fully met: ${requirement.text}` : "A task requirement was not fully met.");
  const attentionItems = [...new Set([...checkNotes, ...criterionNotes, ...limitations.filter(Boolean)])];
  if (status !== "VERIFIED_COMPLETE" && !attentionItems.length) {
    attentionItems.push("Open Quality and supporting details to see which checks or requirements need attention.");
  }
  const kindLabels = {
    transformed_content: "Edited content",
    structured_data_report: "Data analysis",
    reasoned_answer: "Answer",
    project_proposal: "Project proposal"
  };
  const deliverableKind = kindLabels[R.deliverable?.kind] || "Completed work";

  const qualitySummary = el("div", { class: "result-quality-summary" },
    el("div", null, el("strong", null, checks.length ? `${passed}/${checks.length}` : "—"),
      el("span", { class: "small soft" }, "Checks passed")),
    el("div", null, el("strong", null, String(requirements.length)),
      el("span", { class: "small soft" }, "Requirements assessed")),
    el("div", null, el("strong", null, String(verified.length)),
      el("span", { class: "small soft" }, "Evidence passages")));

  const checksDetails = el("details", { class: "assurance-detail" },
    el("summary", null, `Checks and requirements · ${countLabel(checks.length, "check")} · ${countLabel(requirements.length, "criterion", "criteria")}`),
    qualitySummary,
    el("h3", null, "Checks that were run"),
    checks.length ? el("ul", { class: "small assurance-list" }, checks.map((check) =>
      el("li", null, el("span", { class: check.result === "PASS" ? "ok" : check.result === "FAIL" ? "bad" : "warn" }, `${human(check.gate)}: ${String(check.result || "unknown").toLowerCase()}`),
        el("span", { class: "soft" }, ` — ${check.scope || "scope not recorded"}`)))) : el("p", { class: "small soft" }, "No check records were included."),
    el("h3", null, "Your criteria"),
    requirements.length ? el("ul", { class: "small" }, requirements.map((requirement) =>
      el("li", null, `${requirement.text}: `, el("strong", null, human(requirement.disposition)),
        requirement.reviewer_note ? el("span", { class: "soft" }, ` — ${requirement.reviewer_note}`) : null)))
      : el("p", { class: "small soft" }, "No requirement evaluations were included."));

  const evidenceParts = [el("p", { class: "small soft" }, `${verified.length} evidence passage(s) are available to inspect through citations in the deliverable.`)];
  if (reconciliation) {
    const reconciliationStatus = reconciliation.status || "UNKNOWN";
    evidenceParts.push(el("h3", null, "Cross-source reconciliation"),
      el("p", { class: reconciliationStatus === "REVIEW_RECOMMENDED" ? "warn" : "small soft" },
        `${human(reconciliationStatus)}: ${reconciliation.assessed_pair_count || 0} of ${reconciliation.candidate_pair_count || 0} candidate source pairs assessed.`),
      el("p", { class: "small soft" }, (() => {
        if (reconciliationStatus === "NOT_APPLICABLE") return "No comparable cross-source finding pairs were available. No cross-source conclusion was made.";
        if (reconciliationStatus === "PASS") return "All selected comparable pairs were assessed without a material contradiction candidate. This does not establish that unexamined claims or sources are conflict-free.";
        if (reconciliationStatus === "REVIEW_RECOMMENDED") return "Potentially material differences were identified. Probatum has not chosen which source is correct; inspect the source passages before relying on the affected claims.";
        return "The comparison was incomplete or inconclusive. Do not interpret the result as evidence that the sources are consistent.";
      })()));
    if ((reconciliation.candidate_conflicts || []).length) evidenceParts.push(el("ul", { class: "small" }, reconciliation.candidate_conflicts.map((conflict) =>
      el("li", null,
        el("strong", null, `${human(conflict.relation)} · ${human(conflict.severity || "unknown")}`),
        el("p", null, conflict.rationale || "No rationale supplied."),
        el("p", { class: "soft" }, `Finding ${conflict.finding_a_id}: ${conflict.finding_a_source || "source unavailable"}`),
        el("q", null, conflict.finding_a_quote || "No quote captured."),
        el("p", { class: "soft" }, `Finding ${conflict.finding_b_id}: ${conflict.finding_b_source || "source unavailable"}`),
        el("q", null, conflict.finding_b_quote || "No quote captured.")))));
    if ((reconciliation.limitations || []).length) evidenceParts.push(el("ul", { class: "small soft" }, reconciliation.limitations.map((item) => el("li", null, item))));
  }
  const evidenceDetails = el("details", { class: "assurance-detail" },
    el("summary", null, `Evidence and source reconciliation · ${countLabel(verified.length, "evidence passage")}`), ...evidenceParts);

  const limitationParts = [];
  if (limitations.length) limitationParts.push(el("h3", null, "Limitations"), el("ul", { class: "small" }, limitations.map((item) => el("li", null, item))));
  if (rejected.length) limitationParts.push(el("h3", null, "Rejected findings"), el("ul", { class: "small" }, rejected.map((item) => el("li", null, `“${item.claim}” — ${item.reason}`))));
  if (recovery.length) limitationParts.push(el("h3", null, "Recovery and repair history"),
    recovery.map((item) => el("p", { class: "small" }, `Round ${item.from_round} → ${item.to_round}: ${item.result}.` + ((item.fixed_gates || []).length ? " Fixed: " + item.fixed_gates.map(human).join(", ") + "." : ""))));
  if (removed.length) limitationParts.push(el("p", { class: "small soft" }, "Content present in the first draft but not in the final report:"), el("ul", { class: "small bad" }, removed.map((line) => el("li", null, line))));
  if ((R.deviations || []).length) limitationParts.push(el("h3", null, "Recorded deviations"),
    R.deviations.map((deviation) => el("p", { class: "notice small" }, deviation.detail || "A deviation was recorded.")));
  const issueCount = limitations.length + rejected.length + recovery.length + removed.length + (R.deviations || []).length;
  const limitationsDetails = el("details", { class: "assurance-detail" },
    el("summary", null, `Limitations, rejected findings and recovery · ${countLabel(issueCount, "recorded item")}`),
    limitationParts.length ? limitationParts : el("p", { class: "small soft" }, "No additional limitations, rejected findings or recovery events were recorded."));

  const evaluation = R.evaluation || {};
  const actions = R.tools_and_actions || {};
  const reviewerDetails = el("details", { class: "assurance-detail" },
    el("summary", null, "Evaluation and external actions"),
    el("p", { class: "small" }, `Independence: ${human(evaluation.independence_level)}. ${evaluation.note || "No additional evaluator note was recorded."}`),
    el("p", { class: "small soft" }, `Web text is the copy returned by the search provider, not text independently fetched by Probatum. External actions taken: ${actions.external_side_effects ?? "not recorded"}.`));

  const provenanceDetails = el("details", { class: "assurance-detail" },
    el("summary", null, "Artifact identity and assurance provenance"),
    el("dl", null,
      el("dt", null, "Task"), el("dd", null, t.task_id),
      artifactMeta.artifact_id ? [el("dt", null, "Artifact ID"), el("dd", null, artifactMeta.artifact_id)] : null,
      artifactMeta.version !== undefined ? [el("dt", null, "Artifact version"), el("dd", null, String(artifactMeta.version))] : null,
      artifactMeta.sha256 ? [el("dt", null, "Artifact SHA-256"), el("dd", null, el("code", null, artifactMeta.sha256))] : null,
      assuranceArtifact?.artifact_id ? [el("dt", null, "Assurance record ID"), el("dd", null, assuranceArtifact.artifact_id)] : null,
      assuranceArtifact?.sha256 ? [el("dt", null, "Assurance record SHA-256"), el("dd", null, el("code", null, assuranceArtifact.sha256))] : null,
      el("dt", null, "Final status"), el("dd", null, human(status))),
    el("p", { class: "small soft" }, "Identity fields are shown only when supplied by persisted artifact metadata. The task ID is not a substitute for an artifact hash."));

  const resultStatusCard = el("div", { class: `result-status ${statusClass}`, role: "status" },
    el("div", { class: "result-status-copy" },
      el("span", { class: "eyebrow" }, "RESULT STATUS"),
      el("strong", null, statusInfo.label),
      el("p", { class: "small" }, statusInfo.explanation)));

  const attentionCard = attentionItems.length
    ? el("section", { class: "result-attention", "aria-label": "Items to review" },
        el("h3", null, "Important notes before you use this"),
        el("ul", { class: "small" }, attentionItems.map((item) => el("li", null, item))))
    : null;

  const actionsRow = el("div", { class: "result-actions" },
    hasDeliverable ? [
      el("button", { class: "primary-action", onclick: () => downloadText(`probatum-${t.task_id}-result.md`, deliverable) }, "Download result"),
      el("button", { class: "quiet", onclick: async () => {
        try {
          if (!navigator.clipboard?.writeText) throw new Error("Clipboard access is unavailable in this browser.");
          await navigator.clipboard.writeText(deliverable);
          say("The result has been copied.");
        } catch (_) { say("Copying is unavailable here. Use Download result instead."); }
      } }, "Copy text")
    ] : []);

  return section("Your result",
    resultStatusCard,
    attentionCard,
    el("div", { class: "deliverable-heading" },
      el("div", null,
        el("span", { class: "eyebrow" }, deliverableKind.toUpperCase()),
        el("h3", null, hasDeliverable ? "The completed work" : "No deliverable was saved"),
        el("p", { class: "small soft" }, hasDeliverable
          ? "Read the result below. Source citations can be opened to inspect the passages behind them."
          : "Probatum saved an assurance record, but it did not include a usable final document.")),
      actionsRow),
    hasDeliverable
      ? el("div", { class: "deliverable-document" }, reportView(deliverable, byId, worst))
      : el("div", { class: "result-empty" }, "There is no saved result to display or download."),
    el("section", { class: "assurance-explorer", "aria-label": "Detailed assurance record" },
      el("h3", null, "Quality and supporting details"),
      el("p", { class: "small soft" }, "Open a section only when you need more detail about checks, evidence, limitations or record integrity."),
      checksDetails, evidenceDetails, limitationsDetails, reviewerDetails, provenanceDetails));
}

function downloadText(filename, content) {
  const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
  const url = URL.createObjectURL(blob); const link = el("a", { href: url, download: filename });
  document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(url);
}

function reportInline(text, byId, worst) {
  const fragment = document.createDocumentFragment();
  const tokens = /\[F\d+\]|\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`|\[[^\]]+\]\(https?:\/\/[^\s)]+\)/g;
  let cursor = 0;
  for (const match of text.matchAll(tokens)) {
    if (match.index > cursor) fragment.append(document.createTextNode(text.slice(cursor, match.index)));
    const token = match[0];
    const citation = token.match(/^\[(F\d+)\]$/);
    if (citation) {
      const id = citation[1], finding = byId[id];
      const chip = el("button", { class: "chip", type: "button", "aria-expanded": "false", title: "Inspect the saved evidence passage" }, id);
      const panel = el("div", { class: "evidence", hidden: true });
      chip.addEventListener("click", () => {
        const open = chip.getAttribute("aria-expanded") === "true";
        chip.setAttribute("aria-expanded", String(!open)); panel.hidden = open;
        if (open) return;
        panel.replaceChildren(finding ? el("div", null,
          el("p", null, el("q", null, finding.quote || "No quotation captured.")),
          el("p", { class: "soft" }, "Source reference: ", el("code", null, finding.source_ref || finding.source_id || "not recorded")),
          finding.source_type ? el("p", { class: "soft" }, "Source type: " + human(finding.source_type)) : null,
          finding.location ? el("p", { class: "soft" }, "Passage location: " + finding.location) : null,
          el("p", { class: worst[id] === "SUPPORTED" ? "ok" : "warn" }, "Evidence assessment (automated reviewer): " + human(worst[id] || "not checked")))
          : el("span", { class: "bad" }, "No verified finding with this id."));
      });
      fragment.append(el("span", { class: "citation-wrap" }, chip, panel));
    } else if (token.startsWith("**")) fragment.append(el("strong", null, token.slice(2, -2)));
    else if (token.startsWith("*") && token.endsWith("*")) fragment.append(el("em", null, token.slice(1, -1)));
    else if (token.startsWith("`")) fragment.append(el("code", null, token.slice(1, -1)));
    else {
      const link = token.match(/^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/);
      if (link) fragment.append(el("a", { href: link[2], target: "_blank", rel: "noopener noreferrer" }, link[1]));
      else fragment.append(document.createTextNode(token));
    }
    cursor = match.index + token.length;
  }
  if (cursor < text.length) fragment.append(document.createTextNode(text.slice(cursor)));
  return fragment;
}

function reportView(md, byId, worst) {
  const box = el("article", { class: "report" });
  const lines = String(md || "").replace(/\r\n?/g, "\n").split("\n");
  let paragraph = [], list = null, listType = null, code = null, tableRows = [];
  const flushParagraph = () => { if (!paragraph.length) return; box.append(el("p", null, reportInline(paragraph.join(" "), byId, worst))); paragraph = []; };
  const flushList = () => { if (!list) return; box.append(list); list = null; listType = null; };
  const flushTable = () => {
    if (!tableRows.length) return;
    const rows = tableRows.filter((row) => !/^\s*\|?\s*:?-{3,}/.test(row));
    const parsed = rows.map((row) => row.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((cell) => cell.trim()));
    if (parsed.length) {
      const table = el("table");
      parsed.forEach((cells, index) => table.append(el("tr", null, cells.map((cell) => index === 0
        ? el("th", null, reportInline(cell, byId, worst)) : el("td", null, reportInline(cell, byId, worst))))));
      box.append(el("div", { class: "table-scroll report-table" }, table));
    }
    tableRows = [];
  };
  const flushAll = () => { flushParagraph(); flushList(); flushTable(); };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (code) {
      if (/^\s*```/.test(line)) { box.append(el("pre", { class: "report-code" }, el("code", null, code.join("\n")))); code = null; }
      else code.push(line);
      continue;
    }
    if (/^\s*```/.test(line)) { flushAll(); code = []; continue; }
    if (!line.trim()) { flushAll(); continue; }
    if (line.trim().startsWith("|") && line.trim().endsWith("|")) { flushParagraph(); flushList(); tableRows.push(line); continue; }
    if (tableRows.length) flushTable();
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) { flushAll(); const level = Math.min(heading[1].length + 1, 6); box.append(el(`h${level}`, null, reportInline(heading[2], byId, worst))); continue; }
    if (/^\s*(---+|\*\*\*+|___+)\s*$/.test(line)) { flushAll(); box.append(el("hr")); continue; }
    if (/^>\s?/.test(line)) { flushParagraph(); flushList(); box.append(el("blockquote", null, reportInline(line.replace(/^>\s?/, ""), byId, worst))); continue; }
    const unordered = line.match(/^\s*[-*+]\s+(.+)$/);
    const ordered = line.match(/^\s*\d+[.)]\s+(.+)$/);
    if (unordered || ordered) {
      flushParagraph(); const type = unordered ? "ul" : "ol";
      if (!list || listType !== type) { flushList(); list = el(type, { class: "report-list" }); listType = type; }
      list.append(el("li", null, reportInline((unordered || ordered)[1], byId, worst)));
      continue;
    }
    flushList(); paragraph.push(line.trim());
  }
  flushAll();
  if (code) box.append(el("pre", { class: "report-code" }, el("code", null, code.join("\n"))));
  return box;
}

load();
