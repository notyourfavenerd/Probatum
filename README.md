# Probatum

**AI that shows its work: what was checked, what passed, and what remains uncertain.**

**[Live demo](https://probatum-production-8e80ffef.up.railway.app/)** · **[Video walkthrough](https://www.youtube.com/watch?v=HYRa_vWna18)**

Probatum is an AI workspace for producing work that people can inspect; not just answers that people have to trust.

Give Probatum a task, such as preparing a research report or reviewing a document. It helps turn your request into clear requirements, works with the information and tools you authorize, creates the requested result, and checks that result against the agreed requirements. It then presents the work alongside an **assurance record** explaining which checks ran, what they found, and what could not be established.

The central idea is simple: **an AI system saying “I finished” is not the same as showing what it did and how the result was checked.**

## Start here

If you are evaluating Probatum for the first time, follow this path:

1. Read [How a task works](#how-a-task-works) to understand the user journey.
2. Watch the two-task walkthrough described in [Demo walkthrough](#demo-walkthrough).
3. Read [Technical overview](#technical-overview) for the runtime architecture.
4. Run the local setup in [Run Probatum locally](#run-probatum-locally).
5. Use [Architecture](docs/ARCHITECTURE.md) and [API Reference](docs/API.md) when you need implementation detail.

The shortest product description is:

> **Probatum turns a confirmed user request into bounded AI work, then returns the deliverable with an inspectable account of the checks that ran and the uncertainty that remains.**

The repository includes a judge-facing [demo guide](docs/DEMO.md) with the two tasks, expected outcomes, and the technical claims each step is meant to prove.

## Probatum in one example

Imagine you need to compare two software subscriptions for a five-person team using information in a document you provide.

1. **You describe the task.** Ask Probatum to compare the plans, calculate monthly and annual costs, identify missing information, and recommend an option.
2. **You confirm the requirements.** Probatum turns the request into an understandable task outline. You can review and adjust it before work begins.
3. **You provide the source.** Upload the document containing the subscription details. Probatum uses the context approved for that task.
4. **Probatum produces the comparison.** The system plans and runs a workflow using capabilities available to the application.
5. **The result is checked.** Probatum evaluates the deliverable against the requirements and examines relevant evidence. For example, it can identify a claim that is not supported by the supplied source.
6. **You inspect the outcome.** You receive the comparison and an assurance record showing the checks performed, issues found, repairs attempted where appropriate, and questions that remain unanswered.

This example illustrates the product's workflow; it is not a claim that every possible unsupported statement will always be detected.

## What problem does it solve?

AI-generated work can sound convincing while still missing part of a request, relying on weak evidence, misquoting a source, or presenting an assumption as a fact. A polished answer does not automatically reveal whether the work meets the user's requirements.

Probatum is designed to make those parts of the process more visible. It keeps track of:

- **The agreed task:** what the user asked for, the requirements to satisfy, and the constraints to respect.
- **The approved context:** which uploaded documents, selected project sources, or authorized external sources were available to the task.
- **The work performed:** which registered capabilities and permitted tools were used.
- **The checks:** which validations and reviews were run against the deliverable and its execution.
- **The outcome:** which requirements passed, failed, or could not be assessed, together with relevant limitations.

Rather than asking users to rely only on an AI-generated statement of success, Probatum gives them information they can inspect.

## How a task works

A typical task moves through five straightforward stages:

### 1. Agree on the task

Probatum turns your request into a clear outline of the intended result, requirements, constraints, and expected format. You can review and confirm that outline before the work begins.

### 2. Add the relevant information

Provide the documents or project sources the task should use. When external research is available and you authorize it, Probatum can also consult read-only sources. It works from the context approved for that task.

### 3. Plan and do the work

Probatum selects an available workflow and carries out the task using capabilities registered by the application. Those capabilities have defined inputs and outputs; the model cannot add arbitrary executable tools or run arbitrary generated code as part of the workflow.

### 4. Check the result

The assurance process applies checks suited to the task. Depending on the work, these may examine whether requirements were met, whether claims are supported by the available sources, whether citations or quotations are appropriate, and whether the workflow stayed within its execution boundaries. Probatum may attempt a limited repair when a problem is considered repairable, then run relevant checks again.

### 5. Deliver the work and explain the checks

You receive the requested result together with an assurance record. It describes the checks performed, what passed or failed, what evidence was considered, and what remains uncertain or unresolved.

## What do you receive?

Every completed task is intended to provide two complementary outputs:

| Output | What it tells you |
|---|---|
| **The deliverable** | The actual report, analysis, review, transformed content, structured data result, or plan requested. |
| **The assurance record** | What requirements were checked, which checks passed or failed, what evidence was considered, and what remains unknown or unresolved. |

The deliverable is the work you came for. The assurance record helps you evaluate how well that work met the agreed task.

## Examples of what you can do with Probatum

Probatum supports several kinds of work. These examples show the kind of request you could make and the result you should expect. The exact checks depend on the task, available sources, and configured capabilities.

### Research a question or compare options

**Example request:** “Compare three approaches to reducing energy use in a small office. Use the documents I provide and authorized web research where available. Explain the trade-offs, cite the supporting sources, and identify information that is still missing.”

**What you get:** A structured research report with its supporting sources, plus an assurance record showing requirement coverage and the evidence or citation checks that were performed. Web research requires a configured search provider and your authorization.

### Analyze documents against requirements

**Example request:** “Compare these three supplier proposals against our five procurement requirements. For each requirement, show what each supplier has addressed, quote the relevant passage, and identify anything the proposal does not answer.”

**What you get:** A comparison grounded in the supplied documents, with relevant source passages and clear gaps where the material does not provide an answer. Probatum analyzes successfully extracted text; image-only PDF pages may need OCR before they can be assessed.

### Review a software project

**Example request:** “Review this repository for error-handling gaps, duplicated logic, maintainability concerns, and missing tests. Prioritize the findings and support each one with evidence from the supplied files.”

**What you get:** A structured code review describing potential defects, design risks, and test gaps found in the supplied source files. This is a static review: Probatum does not execute uploaded code, so it cannot establish runtime behavior from source inspection alone.

### Transform existing content without losing its meaning

**Example request:** “Turn this technical policy into a plain-language checklist for staff. Keep every obligation, exception, threshold, and deadline. Do not introduce new policy requirements.”

**What you get:** The transformed content and checks related to the requested format and preservation constraints. Semantic fidelity still requires judgment; a passing literal-preservation check cannot prove that every nuance of the original meaning has been retained.

### Analyze structured data

**Example request:** “Analyze this monthly transactions CSV. Report the number of records, totals by category, missing values, and unusual distributions. Explain the calculations and do not make forecasts.”

**What you get:** A structured data profile using bounded descriptive statistics, with checks appropriate to the requested analysis. This task family does not perform forecasting, causal analysis, or inferential statistics.

### Prepare a project plan

**Example request:** “Prepare a rollout plan for introducing a new customer-support process. Include objectives, scope, milestones, dependencies, risks, assumptions, and acceptance criteria.”

**What you get:** A structured project proposal that makes assumptions and decisions still needed visible. Project planning is **PLAN_ONLY**: Probatum proposes the work but does not carry out project actions or external writes.

The workspace also includes human-review checkpoints, reusable workflows, project source libraries, scoped user-controlled memory, usage limits, and data export and deletion features.

## Capability map

The application selects a reviewed workflow from the task family that best matches the confirmed request. The six primary user-facing families are listed below. `reasoned_answer` is an additional source-free path used only when the user explicitly continues without sources.

| Task family | What it does | Main boundary |
|---|---|---|
| **Evidence-backed research** | Researches, compares, explains, or synthesizes information from supplied or authorized sources. | Web results are source snapshots; external write actions are not performed. |
| **Structured document analysis** | Extracts, summarizes, compares, or analyzes supplied documents using source passages. | Only successfully extracted text is analyzed; image-only PDF pages require OCR. |
| **Software project review** | Reviews supplied source files for defects, design risks, maintainability concerns, and test gaps. | Static review only; uploaded code is not executed. |
| **Content transformation** | Rewrites, restructures, simplifies, or adapts supplied content while checking fidelity. | Literal preservation checks do not prove complete semantic equivalence. |
| **Structured data analysis** | Profiles CSV, TSV, JSON, and JSONL data with bounded descriptive statistics. | No forecasting, causal inference, or inferential statistics. |
| **Project planning** | Produces a structured proposal with scope, milestones, risks, dependencies, and acceptance criteria. | `PLAN_ONLY`: no project action or external write is executed. |

Each family is assembled from registered capabilities with declared inputs, outputs, permissions, risk level, and execution constraints. See [the capability registry](probatum/orchestration/registry.py) and [task-family contracts](probatum/kernel/task_families.py).

## Demo walkthrough

The current technical walkthrough shows two outcomes from the same assurance loop.

### Task 1: customer complaint handling guide

The first task shows the normal path. The user describes a customer complaint handling guide, reviews the extracted outcome and acceptance criteria, confirms the exact contract, and runs the workflow. Probatum produces the guide, evaluates it against the confirmed criteria, and displays the deliverable beside its assurance record.

This task demonstrates intent confirmation, role-separated production and evaluation, workflow execution, criterion-level checks, and useful delivery.

### Task 2: controlled unsupported-claim test

The second task deliberately injects an unsupported claim. Probatum evaluates the run against the confirmed contract and keeps unresolved checks visible. `UNKNOWN` is not converted into `PASS`. An unmet mandatory criterion is not hidden. The system records the limitation, describes bounded repair and re-checking, and offers human review instead of quietly presenting the result as verified.

This is a controlled demonstration fault. It is included to show the assurance behavior, not to represent an ordinary user task.

The video is intentionally structured this way. The first task proves that the system can produce useful work. The second proves that the system can expose a result that is not ready to trust.

## What makes Probatum different?

A general-purpose AI chat experience is primarily organised around a conversation and the response it generates. Probatum is organised around a **task and the checks applied to its result**.

That difference appears in three ways:

1. **Requirements are made explicit.** The user can confirm what a successful result should contain before execution.
2. **Execution has defined boundaries.** Workflows are assembled from capabilities registered by the application, and external read tools require task-scoped authorization.
3. **The result is accompanied by an inspectable account of checks.** The assurance record makes it easier to see what was evaluated and where the system still has uncertainty.

Probatum does not remove the need for human judgment. It is intended to give users and reviewers better information with which to exercise that judgment.

## Important boundaries

Probatum is not an unrestricted autonomous agent. In this release:

- It does not execute arbitrary model-generated code or arbitrary computer actions.
- Included external tool adapters are read-only; external write operations are disabled.
- Project planning produces a proposal and does not execute the proposed actions.
- Web research depends on a configured search provider and does not guarantee that every retrieved source is accurate or available.
- A reviewer model can make mistakes, and different models can share the same mistaken assumption.

A `VERIFIED_COMPLETE` outcome means the configured assurance gates passed. **It does not guarantee that every statement in the deliverable is true.** A passing check is evidence about that particular check, not a universal proof of correctness.

## Model providers and routing

Probatum routes by model role: `PRIMARY_MODEL` handles task production and `EVAL_MODEL` handles evaluation. The recommended setup uses one Groq API key and OpenAI-compatible endpoint for both roles, with `openai/gpt-oss-120b` for production and `openai/gpt-oss-20b` for evaluation. Create the key in [Groq Console](https://console.groq.com/keys) and verify current availability in [Groq's supported-model list](https://console.groq.com/docs/models). These are configuration recommendations, not hard-coded provider requirements. Set `EVAL_API_KEY` only when you deliberately want the evaluator to use a separate provider credential.

An optional provider-neutral fallback can be configured for any endpoint implementing OpenAI-compatible Chat Completions. Set `FALLBACK_BASE_URL`, `FALLBACK_API_KEY`, and `FALLBACK_MODEL`; the adapter appends `/chat/completions` to the base URL. Authentication header/scheme, response format (`json_object` or `json_schema`), and output-token parameter (`max_tokens` or `max_completion_tokens`) are configurable. Set JSON Schema mode only when the selected provider/model supports it; Probatum still validates every response against its Pydantic contract. Optional `PRIMARY_FALLBACK_MODEL` and `EVAL_FALLBACK_MODEL` settings allow different models at the same fallback endpoint. The router switches only after retryable provider/network failures or an unusable structured response after one bounded repair; it does not hide invalid credentials or rejected requests. Provider retries use bounded exponential backoff with jitter and respect `Retry-After` within a configured ceiling. Retryable execution-node failures are saved as resumable checkpoints, so a user can resume without repeating nodes whose outputs were already committed. Provider quotas and context limits remain provider-specific. Output-token ceilings are configured per role, and the optional LLM planner is off by default to avoid an extra planning call on every task. Reported token/cost usage is retained across retries, schema repair and provider fallback, including failed operations; unsuccessful calls without provider usage are not assigned invented token estimates. See `.env.example`, [Dependencies and Providers](docs/DEPENDENCIES_AND_PROVIDERS.md), and [Model Performance](docs/MODEL_PERFORMANCE.md) for details.

**Blind and panel review (optional).** Strict tasks call for a blind evaluator that reviews the result without the producer's explanation or earlier verdicts. Configure it with `BLIND_BASE_URL`, `BLIND_API_KEY`, and `BLIND_MODEL`; without it, that check is reported as unknown. A second claim-support reviewer can be configured with the matching `PANEL_*` settings.

## Run Probatum locally

### Requirements

- Python 3.12 or newer.
- A Groq API key for the recommended primary/evaluator setup.
- An API key and OpenAI-compatible Chat Completions endpoint for cross-provider fallback (optional).
- A search-provider key only if you want to enable external web research.

### 1. Get the project ready

**Windows PowerShell**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### 2. Configure the application

Generate a private authentication secret:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Open `.env` and set the generated secret and your model provider details:

```dotenv
PROBATUM_AUTH_SECRET=<generated-secret>
PRIMARY_BASE_URL=https://api.groq.com/openai/v1
PRIMARY_API_KEY=<groq-api-key>
PRIMARY_MODEL=openai/gpt-oss-120b
EVAL_MODEL=openai/gpt-oss-20b

# Optional fallback: uncomment all of these together and fill them in
# FALLBACK_BASE_URL=<openai-compatible-base-url>
# FALLBACK_API_KEY=<fallback-provider-api-key>
# FALLBACK_MODEL=<fallback-model-id>
# FALLBACK_AUTH_HEADER=Authorization
# FALLBACK_AUTH_SCHEME=Bearer
# FALLBACK_RESPONSE_FORMAT=json_object
# FALLBACK_OUTPUT_PARAMETER=max_tokens
PROBATUM_ENABLE_LLM_PLANNER=0
```

The same Groq key serves the production and evaluation model roles when `EVAL_API_KEY` is not set. The fallback is provider-neutral and optional; leave the `FALLBACK_*` lines commented out to run without cross-provider fallback. Only OpenAI-compatible Chat Completions endpoints are supported by this HTTP adapter; other protocols require a dedicated adapter. Keep real credentials in your local environment or secret store; never commit `.env` or expose keys in screenshots, logs, benchmark output, or a public submission. See `.env.example` for token ceilings and retry settings.

### 3. Start the application

```bash
uvicorn --factory probatum.api:create_app --env-file .env --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000> in your browser and create a test account. Interactive API documentation is available at <http://127.0.0.1:8000/docs>.

### 4. Run the tests

Install development dependencies:

```bash
pip install -r requirements-dev.txt
```

Run the repository tests and benchmark fixture dry run:

```bash
pytest -q
python -m benchmark.run --dry-run
```

The benchmark dry run checks the fixture and harness path; it is not a model-backed benchmark result. OCR is optional and requires `requirements-ocr.txt` plus the Tesseract system binary.

## Technical overview

Probatum is implemented as a Python modular monolith with a browser interface served by FastAPI. In production, the API and background worker run as separate processes. Local and demonstration configurations can run jobs inline.

```mermaid
flowchart TD
    A[User request] --> B[Intent: confirm requirements]
    B --> C[Context: approved sources]
    C --> D[Orchestration: validated workflow]
    D --> E[Agents and read-only tools]
    E --> F{Assurance checks}
    F -- repairable --> G[Bounded repair]
    G --> F
    F --> H[Deliverable and assurance record]
```

At a high level, the system is organized into these parts:

| Part | Responsibility |
|---|---|
| **Intent** | Turns the request into requirements and constraints that the user can confirm. |
| **Context** | Ingests documents, tracks source information, retrieves authorized context, and manages scoped memory. |
| **Orchestration** | Plans and runs workflows using registered capabilities and typed artifacts. |
| **Agents and tools** | Perform task-specific work and access explicitly permitted read-only external tools. |
| **Assurance** | Validates outputs, evaluates evidence and requirement coverage, audits execution, and manages bounded repair. |
| **Kernel, workers, and storage** | Manage task state, durable jobs, persistence, and stored artifacts. |

For the full component design and execution flow, see [Architecture](docs/ARCHITECTURE.md).

## Evaluation and evidence

The repository includes automated tests and a benchmark harness intended to exercise selected behaviors and failure cases. The current benchmark corpus contains 25 hand-authored synthetic fixtures across the six primary task families. The source-free `reasoned_answer` path is not treated as an evidence-backed benchmark family. This is a small diagnostic set, not a statistically representative sample of real-world tasks.

Tests using deterministic fixtures or fake providers show how the implementation behaves under those test conditions. They do not establish that a live model provider, search provider, database, object store, or hosted deployment is healthy. Independent human evaluation and live-provider benchmark results are not claimed in this package.

See [Benchmark Methodology](docs/BENCHMARKS.md) for the fixture design, measures, reproduction steps, and limitations.

## Further documentation

- [Architecture](docs/ARCHITECTURE.md) — understand the task lifecycle, orchestration, assurance system, persistence, and boundaries.
- [API Reference](docs/API.md) — inspect endpoints, request and response shapes, authorization, tasks, and tools.
- [Benchmark Methodology](docs/BENCHMARKS.md) — understand the test fixtures, scoring, and evaluation limitations.
- [Security and Privacy](docs/SECURITY.md) — review trust boundaries, controls, and alpha limitations.
- [Dependencies and Providers](docs/DEPENDENCIES_AND_PROVIDERS.md) — review external packages, configurable model endpoints, and optional integrations.
- [Model Performance](docs/MODEL_PERFORMANCE.md) — configure model routing, task budgets, prompt reuse, caching, and free-tier safeguards.
- [Demo walkthrough](docs/DEMO.md) — follow the two-task technical walkthrough and map each screen to the capability it proves.

---
**Release:** `0.24.2-alpha.3`
