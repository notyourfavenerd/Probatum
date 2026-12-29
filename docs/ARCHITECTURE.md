# Probatum Architecture

## 1. Product boundary

Probatum is an assurance-driven task execution runtime. It takes a user request through intent confirmation, authorized context collection, bounded capability execution, validation, evaluation, and outcome reporting.

Its central invariant is:

> A model's assertion that it completed a task is not sufficient evidence of completion. The system evaluates the delivered artifact against the confirmed intent and configured evidence, validation, evaluation, and execution-integrity checks.

`VERIFIED_COMPLETE` means the configured gates passed. It is not a guarantee that every proposition in the deliverable is true.

Probatum exposes six primary task families: `research_report`, `structured_document_analysis`, `software_project_review`, `content_transformation`, `structured_data_analysis`, and `project_planning`. It also registers `reasoned_answer` as a source-free path when a user explicitly continues without sources. Project planning is `PLAN_ONLY`; it produces a proposal and does not execute project actions.

## 2. System overview

```text
Browser UI
   |
   v
FastAPI application and authenticated API
   |
   +--> Intent intake and confirmation
   |
   +--> Context planning, ingestion and retrieval
   |
   +--> Capability registry and workflow planner
   |        |
   |        v
   |     Bounded DAG of registered capabilities
   |        |
   |        +--> Agents / model calls
   |        +--> Typed artifacts and persisted checkpoints
   |        +--> Brokered read-only tools (explicit task consent)
   |
   +--> Assurance controller
   |        +--> Deterministic validators
   |        +--> Evidence and citation review
   |        +--> Intent / quality evaluation
   |        +--> Execution and tool-action audit
   |        +--> Bounded repair and re-check
   |
   +--> Deliverable + Outcome Assurance Record
   |
   +--> Store / object storage / durable worker queue
```

The implementation is a Python modular monolith with a browser UI served by the FastAPI application. Production deployment separates API and worker processes; local/demo configurations can run jobs inline.

## 3. End-to-end task lifecycle

1. **Request capture:** the original user request is persisted.
2. **Intent drafting:** the system extracts the desired outcome, requirements, constraints, and deliverable shape. It may ask for clarification when important information is missing.
3. **User confirmation:** execution does not begin until the user confirms the intent contract.
4. **Context planning:** required and optional context is resolved from uploaded files, explicitly selected project sources, and opt-in scoped memory. External web search/fetch requires configured providers and explicit task-level grants.
5. **Ingestion and retrieval:** supported files are parsed through format-aware extractors. Source metadata and supported location information are retained. Retrieval is bounded and limited to context authorized for the task.
6. **Plan compilation:** the selected task family is mapped to a graph of registered capabilities. The graph is checked for allowed nodes, dependencies, cycles, and typed artifact compatibility.
7. **Execution:** nodes run through the orchestrator, with persisted task state and intermediate artifacts. Independent nodes can execute in bounded dependency waves where declared safe.
8. **Assurance:** validators, verifiers, evaluators, and auditors inspect the artifact, sources, intent coverage, and execution record.
9. **Repair:** where a failure is classified as repairable, Probatum may perform a bounded repair and re-run relevant checks.
10. **Disposition:** application code derives the task outcome from the configured gate results. The deliverable is accompanied by an assurance record and any unresolved limitations.
11. **Optional human review:** a user can pause for approval at supported checkpoints or review the final deliverable. Human review does not silently rewrite the machine assurance outcome.

## 4. Intent and context plane

### Intent contract

The intent layer converts a natural-language request into a structured contract containing the task objective, acceptance requirements, constraints, expected output, and prohibited actions. The original request is retained separately from the confirmed version so later stages can be checked against what the user actually asked.

### Context ingestion

The ingestion boundary supports PDF, DOCX, PPTX, XLSX, CSV, TSV, JSON, JSONL, Markdown, plain text, YAML, XML, HTML, TOML, INI, and selected source/configuration files. Format-aware extractors preserve useful locations such as PDF pages, presentation slides, document sections, and spreadsheet ranges where available. OCR is optional and requires separate system dependencies.

Uploaded content, retrieved web pages, source snippets, memory, and model output are treated as untrusted data. They do not grant permissions, register tools, change confirmed intent, or set assurance status.

### Retrieval and memory

Context planning resolves task requirements against the available source types, scopes, freshness rules, size limits, and permissions. Project and prior-task material must be explicitly selected and authorized. Memory is opt-in and scope-aware. When semantic embedding retrieval is not configured, the application reports its lexical fallback rather than implying semantic retrieval occurred.

## 5. Capability composition and orchestration

Capabilities are registered in application code. Each capability declares a stable identifier and version, supported task families, permitted inputs, typed output artifacts, risk/side-effect level, and execution constraints.

The planner composes a directed acyclic graph (DAG) from that registry. Plan validation rejects unknown or incompatible nodes, invalid dependencies, cycles, and missing required artifact producers. Typed artifacts are passed through declared dependency relationships rather than inferred from arbitrary model prose.

An optional model-assisted planner can propose a graph, but its proposal must retain mandatory assurance stages and pass the same application-owned validation. A model cannot create a capability implementation, register a new tool, grant itself permissions, or execute arbitrary code.

### Supported task families

| Task family | Intended work | Boundary |
|---|---|---|
| `research_report` | Evidence-backed research and report production | External research tools are optional, configured, and consent-gated. |
| `structured_document_analysis` | Extract and compare information from supplied documents | Conclusions remain bounded by successfully ingested context. |
| `software_project_review` | Static review of supplied project files | Does not execute arbitrary project code. |
| `content_transformation` | Transform supplied text or documents | Fidelity checks and review are applied to the transformation. |
| `structured_data_analysis` | Profile and analyze CSV/TSV/JSON/JSONL | Descriptive analysis of bounded structured inputs. |
| `project_planning` | Produce a dependency-aware proposed plan | `PLAN_ONLY`; no external side effects are executed. |

The `reasoned_answer` path is intentionally separate from the source-grounded families. It allows a user to continue without sources, but the resulting answer must not be interpreted as evidence-backed research.

## 5a. What to inspect during judging

The two-task demo maps to the architecture as follows:

| Demo moment | Implementation boundary to inspect |
|---|---|
| User reviews and confirms the task | Intent contract and confirmation gate in `probatum/intent/` and `probatum/compiler/` |
| Customer complaint guide is produced | Registered task workflow, typed artifacts, and role-aware model calls |
| Guide is evaluated and delivered | Assurance controller, requirement coverage checks, and Outcome Assurance Record |
| Unsupported claim is injected | The explicit `unsupported_claim` demonstration fault and its recorded run metadata |
| Result is held for review | `PASS`, `FAIL`, and `UNKNOWN` disposition logic plus the human-review path |

The controlled fault is a demonstration and regression-testing aid. It is not evidence that every unsupported statement in arbitrary work will always be detected.

## 6. Tool boundary

External tools are registered in an application-owned registry and invoked through a permission-enforcing broker. Each operation is checked against task ownership, tool identity/version, declared scope, explicit user grant, schema, availability, and rate/cost limits.

The built-in external integrations are bounded read operations such as web search and public-page fetch. Fetching is restricted to public HTTP(S) resources and validates network destinations and redirects. The current release has no enabled external write adapters. Tool calls are recorded with lifecycle and integrity metadata; timeouts or ambiguous outcomes are not treated as success.

## 7. Assurance and outcome reporting

Assurance is deliberately layered:

- **Deterministic validation:** schema, source/quote presence, citation shape, artifact hashes, requirement mappings, state transitions, permission grants, and tool-action lineage where applicable.
- **Evidence review:** model-assisted checks evaluate whether material claims are supported by available sources and identify unsupported or conflicting material.
- **Intent alignment:** evaluators compare the deliverable with the confirmed task requirements and expected output.
- **Execution audit:** auditors verify that recorded transitions and external tool actions comply with the persisted execution and consent records.
- **Bounded repair:** repairable failures may trigger a limited revision followed by relevant re-validation.

The Outcome Assurance Record identifies the checks performed and their outcomes, evidence references, deviations, and limitations. A check result is evidence about that check; it is not a universal truth certificate. Model reviewers are fallible and may share errors with the producer model.

## 8. State, persistence, and resilience

The persistence layer supports SQLite for local/demo/test use and PostgreSQL for production configuration. Large sources and deliverables can use a local or S3-compatible object-store adapter. Production uses a separate worker and durable database-backed job queue with leases, bounded attempts, checkpoints, and recovery behavior.

Task state, job state, and outcome disposition are distinct. A worker job marked successful is not, by itself, proof that the task reached a verified outcome. Quotas and execution ceilings bound model calls, tokens, ingestion, concurrency, and runtime. Provider timeouts, retry classification, provider health, circuit breaking, and explicit `UNKNOWN` outcomes help avoid treating ambiguous execution as success.

Model calls use role-aware routing: the primary role handles production and the evaluator role may use a lighter model. An optional provider-neutral fallback endpoint can be configured for any OpenAI-compatible Chat Completions API. Its endpoint, credential, model identifier, authentication header/scheme, structured-output mode and output-token parameter are supplied through environment configuration; no provider hostname, account identifier, model ID or capability allowlist is embedded in the router. The adapter appends `/chat/completions` to the configured base URL. Providers using a different API protocol require a dedicated adapter implementing the `Model` interface. The fallback is used after retryable primary-provider failures or an unusable structured response that remains invalid after one bounded same-provider repair. Authentication and rejected requests do not trigger provider switching. Provider retries use bounded exponential backoff with jitter and honour Retry-After within a configured ceiling. The provider circuit breaker counts only transient availability failures and admits one half-open recovery probe after cooldown. JSON Schema mode is explicitly selected per configured endpoint/model when supported; otherwise JSON object mode is used. Output-token ceilings are applied per role, selected-provider metadata is attached to usage attribution, and the model-call budget counts one logical Probatum model operation rather than charging a user twice for a bounded fallback attempt. Provider-reported tokens and costs from every completed response in that logical operation—including a response followed by a failed schema-repair request or an ultimately failed fallback—are still metered and attributed to the provider/model that consumed them. Failed calls without provider-reported usage are not assigned invented token estimates. Provider quotas still apply independently and are not made unlimited by routing.

Retryable DAG-node failures are persisted as PAUSED_RETRYABLE with their attempt history. A user-triggered resume reuses committed node artifacts and re-executes only nodes still pending or marked FAILED_RETRYABLE; successful dependency nodes are not repeated. This is a resumable checkpoint boundary, not an automatic replay of the entire task.

Production-specific operational controls must still be configured and tested in the target environment. Local tests do not prove a live PostgreSQL, S3, search-provider, or hosted-model integration is healthy.

## 9. Security and privacy boundaries

- Account sessions and resource reads are checked against persisted owner and tenant membership.
- Tasks are private by default; sharing is explicit and role-scoped.
- Uploaded files and retrieved content are untrusted; ingestion applies type, size, structure, and scanning controls according to deployment configuration.
- Provider credentials are kept in configuration/secrets and redacted from supported provider-visible/logging paths.
- User consent is required for the registered read-only external tools.
- Frontend visibility is not an authorization boundary; authorization is rechecked server-side.

See [Security and privacy](SECURITY.md) for residual limitations and deployment caveats.

## 10. Repository map

| Area | Main implementation |
|---|---|
| API and browser UI | `probatum/api/` |
| Intent contracts and intake | `probatum/intent/`, `probatum/contracts/intent.py`, `probatum/compiler/` |
| Context ingestion, retrieval, memory | `probatum/context/` |
| Agents and capability registry | `probatum/agents/`, `probatum/capabilities/` |
| Planning and execution | `probatum/orchestration/` |
| Registered tools and broker | `probatum/tools/` |
| Validation and assurance | `probatum/validators/`, `probatum/verifiers/`, `probatum/evaluators/`, `probatum/auditors/`, `probatum/assurance/` |
| Persistence and state | `probatum/kernel/`, `probatum/storage/` |
| Durable workers and operations | `probatum/workers/`, `probatum/ops/`, `probatum/observability/` |
| Reusable workflows and review | `probatum/skills/`, `probatum/reviews/` |
| Benchmark harness | `benchmark/`, `tests/test_benchmark.py` |

## 11. Explicit non-goals

Probatum is not a universal autonomous computer-use system, arbitrary code execution environment, or unrestricted external-action agent. It does not enable external write tools in this release. It does not guarantee factual truth merely because a configured assurance profile returns `VERIFIED_COMPLETE`.
