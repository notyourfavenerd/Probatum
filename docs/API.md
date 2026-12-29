# Probatum HTTP API reference

All routes except `/health`, `/ready`, `/auth/register`, `/auth/login`, `/auth/recover` and `/` require `Authorization: Bearer <token>`. Account sessions are preferred. `PROBATUM_TOKEN` can enable legacy single-user demo access. All resources described here are scoped to the authenticated owner.

FastAPI's interactive OpenAPI page is available at `/docs` when running locally.

## Start here

For the browser workflow, follow this order:

1. Register or log in through `/auth/register` or `/auth/login`.
2. Create a task and inspect the drafted intent contract.
3. Confirm the contract before execution.
4. Upload or select the sources required by the task.
5. Run the task and inspect the deliverable, assurance record, gate results, and any review state.

The endpoint tables below are the exhaustive reference. The user-facing product flow and the two-task assurance demonstration are described in the repository [README](../README.md) and [demo guide](DEMO.md).

## Account

| Method | Route | Purpose |
|---|---|---|
| POST | `/auth/register` | Create an account and session |
| POST | `/auth/login` | Authenticate and issue session |
| POST | `/auth/logout` | Revoke current account session |
| GET | `/auth/sessions` | List sessions for the current account (hashed client metadata only) |
| DELETE | `/auth/sessions/{session_id}` | Revoke one of the current user's sessions |
| POST | `/auth/logout-all` | Revoke all current-account sessions |
| POST | `/auth/password` | Verify current password, rotate password and revoke sessions |
| POST | `/auth/recovery-codes/rotate` | Rotate one-time recovery codes after password verification |
| POST | `/auth/recover` | Complete a recovery-code password reset; response does not reveal account/code validity |
| GET | `/me` | Current owner identity |

Register/login request:

```json
{"email":"user@example.com","password":"at-least-12-characters"}
```

## Workspace, task and project authorization

| Method | Route | Purpose |
|---|---|---|
| GET | `/tenants` | List current user's workspaces |
| GET | `/tenants/{tenant_id}/members` | List members (workspace admin/owner) |
| POST | `/tenants/{tenant_id}/members` | Add an existing active account as VIEWER, MEMBER or (owner-only) ADMIN |
| PATCH | `/tenants/{tenant_id}/members/{member_id}` | Change an eligible member's role |
| DELETE | `/tenants/{tenant_id}/members/{member_id}` | Remove a member and revoke their project grants |
| GET | `/tenants/{tenant_id}/membership-events` | Inspect hash-verified membership history (admin/owner) |
| GET | `/tenants/{tenant_id}/security-events` | Inspect hash-verified security events (admin/owner) |
| POST | `/tasks/{task_id}/sharing` | Set task visibility to PRIVATE or TENANT_SHARED (owner) |
| GET | `/projects` | List project libraries available to the authenticated user (metadata only) |
| GET | `/projects/{project_ref}/members` | List project collaborators (project owner) |
| POST | `/projects/{project_ref}/members` | Grant project VIEWER or EDITOR access (project owner) |
| DELETE | `/projects/{project_ref}/members/{member_id}` | Revoke project access (project owner) |

Workspace roles are VIEWER, MEMBER, ADMIN and OWNER. Task visibility is PRIVATE unless the owner explicitly changes it. Project reads require both an active project grant and active workspace membership. Shared task readers do not receive the owner's reusable skill manifest or tool-action ledger. All these checks are repeated in the repository/API path; frontend visibility is not an authorization control.

## Capabilities and task families

| Method | Route | Purpose |
|---|---|---|
| GET | `/capabilities` | List registered built-in capabilities, tools and task-family catalogue |
| GET | `/capabilities?task_family=research_report` | Filter capabilities to a supported family |
| GET | `/task-families` | List family versions, purpose, supported inputs and limitations |

The six primary user-facing families are `research_report`, `structured_document_analysis`, `software_project_review`, `content_transformation`, `structured_data_analysis` and `project_planning`. The registry also exposes `reasoned_answer` for the explicit source-free continuation path. Capability manifests expose typed required/optional artifact kinds, output types, family support, composition-extension admission, model requirements and parallel-safety declarations. Unknown family IDs return HTTP 422. Planning is bounded to registered application capabilities; this endpoint does not expose arbitrary agent spawning.

### Task-family execution details

- `content_transformation`: requires at least one successfully extracted source; supported text inputs include Markdown, text, HTML, CSV, JSON, YAML and PDF page text. The result is checked for literal preservation and reviewed semantically.
- `structured_data_analysis`: accepts `.csv`, `.tsv`, `.json` and `.jsonl`. Each source is limited to 5 MB, 20,000 records, 200 columns and 64,000 characters per cell. Descriptive statistics only; duplicate JSON keys and malformed structured records are rejected.
- `project_planning`: produces a dependency-validated project proposal in `PLAN_ONLY` mode. No task action or external write is performed.

For `STRICT` family assurance, configure the separate `BLIND_BASE_URL`, `BLIND_API_KEY` and `BLIND_MODEL`. If the blind evaluator is missing or shares an identity with the producer/reviewer, the blind gate is `UNKNOWN` and the task cannot be treated as verified complete. Content transformation and project planning also require a distinct evaluator for semantic fidelity/alignment.

## Memory

| Method | Route | Purpose |
|---|---|---|
| GET | `/memory/capabilities` | Report configured memory retrieval mode, provider identity and feature flags |
| GET | `/memory` | List the current owner's memories; accepts `scope`, `scope_ref`, `include_stale` |
| POST | `/memory/search` | Search memory by hybrid embedding/BM25 or explicit lexical fallback |
| GET | `/memory/conflicts` | List unresolved potential/confirmed conflicts; `include_resolved=true` includes history |
| POST | `/memory/conflicts/{conflict_id}/resolve` | Apply an atomic, version-safe user decision |
| POST | `/memory` | Create explicit USER / PROJECT / WORKFLOW memory |
| GET | `/memory/{memory_id}` | Read an owned memory |
| PATCH | `/memory/{memory_id}` | Update label/content/tags/status/scope/expiry/freshness |
| POST | `/memory/{memory_id}/revalidate` | Mark memory active and refresh verification timestamp |
| DELETE | `/memory/{memory_id}` | Delete memory, vectors and conflict projections |

For PROJECT and WORKFLOW memory, `scope_ref` is required. The exact reference must be supplied in memory search or context finalization to retrieve it. Memory inclusion in a task is opt-in (`include_memory=true`).

Example create request:

```json
{
  "label": "Preferred report style",
  "content": "Use concise prose and cite material claims.",
  "scope": "PROJECT",
  "scope_ref": "project:alpha",
  "tags": ["writing", "reporting"],
  "freshness_ttl_days": 180
}
```

`source_task_id` is checked for owner access. `source_hash`, when supplied, is recorded as user-provided and is not independently verified. `expires_at` must be timezone-aware ISO-8601. TTL is user-specified; memory without a TTL or expiry does not become stale solely due to age.

Memory search example:

```json
{
  "query": "How should the Alpha project report be written?",
  "limit": 8,
  "scopes": ["USER", "PROJECT"],
  "scope_refs": {"PROJECT": "project:alpha"}
}
```

The response identifies the actual method (`HYBRID_EMBEDDING_BM25`, `BM25_LEXICAL_FALLBACK` or no-match), provider identity (when used), candidate count, limitations and score/provenance metadata. `/memory/capabilities` reports configuration only; `provider_health` remains `NOT_CHECKED` until a provider operation runs. Hybrid ranking weights are heuristics, not calibrated probabilities. Conflict resolution options are `KEEP_NEW`, `KEEP_EXISTING`, `KEEP_BOTH`, `MARK_BOTH_STALE` and `DISMISS`; decisions are accepted only when the captured memory versions still match.

Deleting a memory removes its stored vectors and conflict projections, but does not rewrite immutable task source snapshots created when the memory was included in an earlier task.

## Project document library and semantic source retrieval

Project sources are private to the authenticated owner and exact `project_ref`. The reference must match `[A-Za-z0-9][A-Za-z0-9._:-]{0,159}`. Multipart ingestion supports PDF, DOCX, PPTX, XLSX, CSV, TSV, JSON, JSONL, Markdown, plain text, YAML, XML, HTML, TOML, INI and selected source/configuration files. PDF pages, document headings/paragraphs/tables, presentation slide/shape regions and spreadsheet sheet/cell ranges are preserved where supported. Per owner/project limits are 500 records and 100 MiB of stored UTF-8 text; individual uploads are limited to 15 MB for PDF and 20 MB for other supported files.

| Method | Route | Purpose |
|---|---|---|
| GET | `/projects` | Discover owned and actively shared project libraries; returns references and source counts, never source text |
| POST | `/projects/{project_ref}/sources` | Legacy JSON text upload |
| POST | `/projects/{project_ref}/sources/upload` | Upload any supported document as multipart form field `upload` |
| GET | `/projects/{project_ref}/sources` | List metadata for project sources (text excluded) |
| POST | `/projects/{project_ref}/sources/pdf` | Legacy PDF upload; delegates to secure document ingestion |
| DELETE | `/projects/{project_ref}/sources/{source_id}` | Delete an owned project source and its cached embedding |
| POST | `/tasks/{task_id}/context/retrieve` | Search task sources and/or an explicitly selected project library, then import matching project material into task context |

Text source request:

```json
{
  "filename": "project-charter.md",
  "text": "The project scope, exclusions and deliverables are ..."
}
```

Document upload request: `multipart/form-data` with field `upload`. PDF uploads are limited to 15 MB and 200 pages; other supported document formats are limited to 20 MB. The ingestion service additionally enforces archive expansion/member/compression-ratio bounds, JSON depth/node limits, table row/column/cell bounds, maximum extracted block count and text size. Scanned PDF pages remain `OCR_REQUIRED` until OCR is explicitly invoked and succeeds. Suspicious uploads are quarantined and contain no extracted text.

Context retrieval request:

```json
{
  "query": "Find the scope boundaries and accepted deliverables",
  "limit": 8,
  "include_task_sources": true,
  "project_ref": "project:alpha",
  "task_refs": ["prior-task-id-1", "prior-task-id-2"]
}
```

`include_task_sources` defaults to `true`. Supply an exact `project_ref` to include project-library records; set `include_task_sources=false` for project-only/history-only search. `task_refs` is an explicit list of prior task IDs (up to 10); every prior task is checked against the authenticated owner before any text is read. Historical retrieval is never implicit. Probatum considers up to 50 historical source records per query. At least one scope must be selected. The target task must belong to the current owner and must still be accepting context.

The response includes:
- `retrieval_method`: `HYBRID_SOURCE_EMBEDDING_BM25`, `BM25_LEXICAL_FALLBACK` or `NO_SOURCE_CANDIDATES`;
- `selected_task_refs`: the exact prior task IDs requested (when any), after owner-scoped validation;
- `candidate_count` and `returned_count`;
- provider identity when embeddings were used;
- `query_sha256` and limitations;
- result metadata including source scope, source hash, lexical score, semantic similarity, combined relevance score, flags and provenance;
- an `import` object showing project sources copied into task-local snapshots and task sources already present.

Full source text is not returned by this search endpoint. Project documents and historical task sources imported into a task are saved as task source records with origin project/task/source IDs, source hash, retrieval query hash, ranking method/scores and explicit selection authorization. These snapshots remain available to the active task until the root source is revoked. Source revocation recursively redacts tracked copies and descendants as described below.

Task and project source embeddings use the same `PROBATUM_EMBEDDING_*` provider as memory embeddings. The provider receives the document text when a vector is first created and receives the search query for semantic retrieval. If embeddings are absent or the provider fails, the response explicitly reports lexical fallback. Ranking is a relevance heuristic only; it does not establish source truth, entailment, completeness or authority. Sources with zero score are excluded rather than returned to fill the requested limit.

### Source revocation and redaction

| Method | Route | Purpose |
|---|---|---|
| DELETE | `/tasks/{task_id}/context/sources/{source_id}` | Revoke an owned task source and recursively redact tracked task-history copies |
| DELETE | `/projects/{project_ref}/sources/{source_id}` | Revoke a project-library source and recursively redact imported task copies and history descendants |

Both routes accept an optional JSON body `{"reason":"..."}`. The operation replaces source text with an empty `REVOKED` tombstone, preserves the original SHA-256 and revocation metadata, removes associated searchable embeddings, and appends task-level audit events. Repeated calls are idempotent. The response includes the root source hash, revocation time, number of derived copies and affected task IDs. `GET /tasks/{task_id}` includes `source_revocation_alerts` for affected tasks.

Revocation does **not** rewrite existing generated report or assurance artifacts. Those remain historical records. The execution auditor reports `source_revocation_awareness=UNKNOWN` when source revocation events affect a task; the assurance outcome cannot be treated as freshly verified. The UI warns that affected output must be reassessed or rerun. This is not retroactive scrubbing of generated prose.

## Tasks and context

| Method | Route | Purpose |
|---|---|---|
| POST | `/tasks` | Store immutable original request and draft intent contract |
| GET | `/tasks/{task_id}` | Read an owned task, sources, artifacts, review records and active job |
| GET | `/tasks/{task_id}/events` | Read task event hash chain |
| GET | `/tasks/{task_id}/assurance` | Read assurance record if available |
| POST | `/tasks/{task_id}/retry` | Retry intent drafting after a model error |
| POST | `/tasks/{task_id}/answers` | Supply clarifications/corrections and redraft intent |
| POST | `/tasks/{task_id}/confirm` | Confirm specified intent-contract version |
| POST | `/tasks/{task_id}/context/files` | Legacy JSON text/code/data upload |
| POST | `/tasks/{task_id}/context/upload` | Upload supported document/data formats as multipart form field `upload` |
| POST | `/tasks/{task_id}/context/pdf` | Legacy PDF upload; delegates to secure document ingestion |
| POST | `/tasks/{task_id}/context/pdf/ocr` | Explicitly run separately configured OCR over scanned PDF pages |
| POST | `/tasks/{task_id}/context/search` | User-initiated web search and snapshot |
| POST | `/tasks/{task_id}/context/retrieve` | Semantic/lexical source retrieval across task and selected project sources |
| POST | `/tasks/{task_id}/context/finalize` | Build context manifest, criterion coverage and opt-in memory snapshots |
| POST | `/tasks/{task_id}/run` | Enqueue task execution (202); inline only in test/development mode |
| POST | `/tasks/{task_id}/pause` | Request pause after the next safely committed execution wave or assurance artifact |
| GET | `/tasks/{task_id}/control` | Read whether a pause is pending |

Task and project uploads share the same ingestion, structural inspection, quarantine and provenance pipeline. The service records the original file hash, extraction format, block/page/sheet/slide range, parser status, scan result, and limitations. Uploaded content is never treated as executable instructions. ClamAV is integrated through `PROBATUM_CLAMSCAN_PATH` or `PATH`. With `PROBATUM_REQUIRE_MALWARE_SCAN=1`, the upload fails closed and is quarantined when ClamAV is unavailable or errors. With the default `0`, a missing scanner is recorded as `NOT_CONFIGURED` and the task can only carry the corresponding explicit limitation; this is not proof that the file is malware-free.

OCR is a distinct Tesseract-backed capability, disabled by default. Set `PROBATUM_ENABLE_OCR=1`, install the packages in `requirements-ocr.txt`, and install the OS Tesseract executable before calling `/tasks/{task_id}/context/pdf/ocr`. Each invocation is bounded to five pages (12 million rendered pixels/page, 40 million pixels/request, bounded subprocess timeout). The result records engine/version, confidence and limitations. OCR-derived text is saved as a new immutable source reference (with `#ocr=` suffix) pointing to its original page; the original `OCR_REQUIRED` record is retained. Pages beyond limits or failed pages stay unavailable and are not considered successfully extracted.

The task source store enforces a 2,000,000-character aggregate cap and a maximum source-record count. The `ContextRequirementSet` is built from confirmed intent, family capability input contracts, pinned skill requirements, assurance profile, explicitly selected source types and authorized project/prior-task/memory references. The compiled `ContextPacket` is bounded by `PROBATUM_CONTEXT_BUDGET_CHARS` (default 120,000; application maximum 500,000). Sufficiency dispositions are deterministic (`SUFFICIENT`, `SUFFICIENT_WITH_LIMITS`, `INSUFFICIENT`, `NEEDS_USER_INPUT`); optional semantic assessment is advisory and cannot independently set PASS.

### Document ingestion and context contracts

`POST /tasks/{task_id}/context/upload` and `POST /projects/{project_ref}/sources/upload` accept one multipart file in the `upload` field. The detected file type must agree with its supported extension, signature and declared MIME type. Supported document formats are PDF, DOCX, PPTX, XLSX, CSV, TSV, JSON, JSONL, Markdown, plain text, YAML, XML, HTML, TOML, INI and selected source/configuration formats. The response includes `file_sha256`, `format`, block-level references/hashes/status, `malware_scan`, `quarantined`, `quarantine_reasons` and `limitations`.

A quarantined block has `QUARANTINED` status and no extracted source text. It is excluded from context selection and retrieval. An unavailable optional antivirus scanner is a disclosed limitation; deployments that accept untrusted external uploads should configure ClamAV and set `PROBATUM_REQUIRE_MALWARE_SCAN=1`.

For OCR, upload the PDF normally first. The scanned page is reported as `OCR_REQUIRED`. Explicitly call `/tasks/{task_id}/context/pdf/ocr` with the PDF again after enabling OCR. The second request creates immutable derived records with refs such as `filename.pdf#page=1#ocr=<digest>`; it does not replace the initial page snapshot. OCR must be re-run for the original PDF if further pages remain `OCR_REQUIRED` because of the five-page per-request cap.

Context-finalize request example:

```json
{
  "missing": [],
  "include_memory": true,
  "memory_scopes": ["USER", "PROJECT"],
  "memory_scope_refs": {"PROJECT": "project:alpha"}
}
```

The context manifest includes source-retrieval rankings, criterion-level candidate coverage, model-assisted relevance assessment when enabled, and semantic-source import history. These records are advisory; they do not prove factual truth or completeness and do not independently grant assurance PASS. Opt-in memory retrieval creates immutable task snapshots with memory version, scope and provenance.

Pause request:

```json
{
  "reason": "Please inspect the evidence before the report is assembled.",
  "title": "Review evidence checkpoint",
  "instructions": "Inspect the completed findings and approve or reject continuation."
}
```

The response identifies `phase` as `EXECUTION` or `ASSURANCE`. During execution, the current specialist dependency wave is allowed to finish and commit before review is requested. During assurance, the current validator/evaluator call completes and its result is persisted before the pause. Probatum never terminates an in-flight model call mid-operation.

## Human review and approval

| Method | Route | Purpose |
|---|---|---|
| GET | `/reviews?status=PENDING` | List pending reviews for the current owner (omit status for all) |
| GET | `/tasks/{task_id}/reviews?status=PENDING` | List reviews for an owned task |
| POST | `/tasks/{task_id}/reviews` | Request review of a completed assurance deliverable |
| POST | `/reviews/{review_id}/decision` | Approve/reject a pending immutable review snapshot |

The `status` filter accepts `PENDING`, `APPROVED`, `REJECTED` or omission. Active review types are `PLAN_APPROVAL`, `EXECUTION_INTERVENTION`, `ASSURANCE_INTERVENTION` and `DELIVERABLE_REVIEW`.

### Plan approval lifecycle

When the confirmed intent contract contains one or more `required_approvals`, Probatum validates the plan, snapshots the original request, intent contract, compiled spec, exact plan, required approvals and plan SHA-256, then pauses the task in `WAITING_FOR_APPROVAL`. No plan node begins execution while that review is pending.

The user must inspect the snapshot, then submit:

```json
{
  "expected_version": 1,
  "decision": "APPROVE",
  "comment": "The plan matches the confirmed objective."
}
```

`decision` must be `APPROVE` or `REJECT`. `expected_version` prevents stale decisions. The decision transaction verifies that the task remains paused for this review and that the current plan ID/hash match the reviewed snapshot. Approval queues an idempotent resume job. Rejection atomically moves the task to `FINALIZED` with `outcome=BLOCKED` and an audit record.

A repeat of the same already-committed decision is idempotent. A conflicting decision or stale version returns HTTP 409. If an approved task has already resumed or finalized, a replay does not create a second execution job.

### Execution intervention lifecycle

A user calls `POST /tasks/{task_id}/pause` while a task is `RUNNING`. Probatum waits for the active dependency wave to commit, then creates an `EXECUTION_INTERVENTION` snapshot containing the plan hash, checkpoint hash, node status/attempts and artifact ID/version/hash set. The task enters `WAITING_FOR_REVIEW`. Approval queues an idempotent resume job pinned to the same plan; rejection atomically finalizes the run as `BLOCKED`. If the checkpoint or plan changes while pending, the old approval cannot be applied.

### Assurance intervention lifecycle

A user may request a pause while the task is `ASSEMBLED`, `ASSURING` or `REPAIR_PENDING`. The controller waits until the current assurance output is committed (reconciliation, quote/citation validation, support evaluation, report review, alignment, execution audit, blind evaluation or repair write). It then creates an `ASSURANCE_INTERVENTION` snapshot containing the assurance stage, exact plan hash and every persisted artifact ID/kind/version/hash. Approval resumes the assurance controller from those persisted artifacts through the durable worker path; it does not restart completed execution nodes or completed checks. Rejection atomically blocks the run. Any checkpoint or plan mutation invalidates the pending snapshot.

This approval is permission to continue processing, not an override of the assurance result. It does not let a reviewer change `PASS`, choose which contradictory source is true or promote an UNKNOWN gate.

### Deliverable review lifecycle

A deliverable review can be requested after an `assurance_record` artifact exists:

```json
{
  "title": "Review completed deliverable",
  "instructions": "Check the report against my confirmed acceptance criteria."
}
```

The review snapshot includes the artifact ID, version, content and SHA-256. A human decision records `APPROVED` or `REJECTED` on the review object. It does not rewrite the automated Outcome Assurance Record or alter the already computed task outcome. A new artifact version is required for a new distinct deliverable review.

The browser UI displays a pending-review inbox when no task is selected, lets the user open the relevant task, inspect the exact plan/deliverable snapshot and record a decision.

Human approval is not factual verification. It records a user decision about the exact snapshot and does not override validators, evidence checks or other mandatory assurance gates.

## Cross-source evidence reconciliation

The Outcome Assurance Record includes `evidence_reconciliation` with candidate finding pairs, relationship/severity labels, rationale, source references and verbatim quotes. The deterministic candidate selector compares up to 24 findings and 30 cross-source pairs; a typed model evaluator classifies only supplied pair IDs.

- `PASS`: every selected comparable pair was assessed and no material contradiction candidate was reported. This does not establish consistency outside the selected pairs.
- `REVIEW_RECOMMENDED`: one or more potentially material contradiction candidates were reported. The reconciliation gate remains UNKNOWN; Probatum does not choose a winning source.
- `UNKNOWN`: the assessment was incomplete, truncated or uncertain.
- `NOT_APPLICABLE`: no comparable cross-source pair was available. No comparison was made; gate aggregation does not treat this as evidence of consistency.

The task result UI displays the source pair references, quoted passages and evaluator rationale. A user can request a deliverable review against the exact assurance-record hash. A human review records acceptance/rejection but does not mutate the machine gate or prove factual correctness.

## Jobs

| Method | Route | Purpose |
|---|---|---|
| GET | `/jobs/{job_id}` | Read a job associated with an owned task; worker secrets/tokens are not exposed |
| GET | `/jobs/{job_id}/events` | Read the append-only owner-scoped job lifecycle events |
| POST | `/jobs/{job_id}/cancel` | Request safe cancellation of a queued/active job |
| POST | `/jobs/{job_id}/pause` | Request pause at the next safe job/task boundary |
| POST | `/jobs/{job_id}/resume` | Resume an explicitly paused job |
| GET | `/usage` | Read owner-scoped usage counters and effective platform/user ceilings |
| PUT | `/usage/limits` | Lower an allowed owner usage ceiling; platform hard limits cannot be raised |
| POST | `/data/exports` | Create an owner-scoped export package as a durable object |
| GET | `/data/exports/{export_id}` | Read an owned export's status and object reference |
| DELETE | `/account/data` | Request account/workspace deletion after exact email confirmation |

Production mode uses PostgreSQL as the authoritative database and durable queue, and runs the API and worker as separate processes/containers. Claims use transactions and `FOR UPDATE SKIP LOCKED`, advisory locks enforce cross-replica concurrency quotas, and lease tokens plus generations fence stale workers. Jobs support heartbeats, bounded/delayed retries, expired-lease recovery, cancellation, pause/resume, dead-letter state and job event history. Task artifact/checkpoints support at-least-once resume. Exactly-once execution is not guaranteed for arbitrary external side effects; external write tools remain disabled.

## Reusable skills

| Method | Route | Purpose |
|---|---|---|
| POST | `/tasks/{task_id}/skill` | Create a workflow draft from an eligible completed task |
| GET | `/skills` | List current owner's workflows |
| GET | `/skills/{skill_id}` | Read an owned workflow and admission checks |
| POST | `/skills/{skill_id}/negatives` | Add a negative trigger example |
| POST | `/skills/{skill_id}/tests` | Enqueue a version- and manifest-hash-pinned durable `SKILL_TEST` job |
| POST | `/skills/{skill_id}/approve` | Approve a draft only after tests and admission checks pass |
| POST | `/skills/{skill_id}/invoke` | Start a task pinned to an approved workflow version |

Skills compose registered, versioned capabilities. The skill API view includes `task_family`, `task_family_version` and pinned `capability_refs` so the UI can show which family and versions a workflow replays. They are not arbitrary uploaded code and cannot obtain unregistered tool scopes. Skill tests, task runs and plan-approval resumes all use the durable leased worker queue. The API contains no FastAPI `BackgroundTasks` execution path. `PROBATUM_INLINE_JOBS=1` is limited to synchronous local/test execution of the same persisted worker job, not production background execution.


## Claim uncertainty ledger, reviewer panel and execution intelligence

The task Outcome Assurance Record includes a `claim_uncertainty_ledger` object. There is no separate public write route for this artifact; it is generated by the assurance controller from the persisted report, support-evaluation statements, quote-verified findings, source metadata and cross-source reconciliation artifact. Each claim records its text, citation/finding IDs, support verdict, status, source/quote hashes, linked conflict assessments and uncertainty reasons. The graph contains `CLAIM`, `FINDING` and `SOURCE` nodes linked by `CITES` and `ATTRIBUTED_TO` edges.

Claim statuses are `MODEL_SUPPORTED`, `SUPPORTED_WITH_LIMITATIONS`, `CONFLICT_CANDIDATE`, `SOURCE_REVOKED`, `UNVERIFIABLE`, `MODEL_NOT_SUPPORTED` and `INSUFFICIENT_SUPPORT`. Ledger status is `PASS`, `PASS_WITH_LIMITATIONS`, `UNKNOWN` or `FAIL`. `PASS_WITH_LIMITATIONS` means the claims actually assessed were model-supported but the broader source context has visible unread/excluded-source limitations. The task-level outcome still includes those limitations. `MODEL_SUPPORTED` is not deterministic truth and does not represent a calibrated probability.

The `support` assurance artifact can include a `panel` object and optional `secondary_assessment`. Configure `PANEL_BASE_URL`, `PANEL_API_KEY` and `PANEL_MODEL` to enable a second support reviewer. Probatum runs it only when its configured evaluator identity is distinct from the primary evaluator. A missing or same-identity reviewer is recorded as `SINGLE_REVIEWER`; provider/model identity separation is evidence of configuration separation, not guaranteed epistemic independence. Disagreement produces an `INSUFFICIENT` combined claim verdict. The panel never uses majority voting, and agreement is reported as `MODEL_AGREEMENT`, not proof. This panel is distinct from `BLIND_*` evaluation.

Each committed orchestration dependency wave also creates a `wave_coordination` artifact. It reports participants, capability versions, output hashes, declared output-kind handoff status, duplicate text and potential numeric-divergence signals. Duplicate wording is not independent corroboration. Numeric differences are candidate signals only and must be resolved using source-aware comparison; the coordinator does not select a winning claim.

Node result/history records may include `failure_category`, `recovery_action` and a bounded `recovery_history`. Actions include `RETRY_BOUNDED`, `CONFIGURATION_REQUIRED`, `FAIL_PERMANENT` and `ESCALATE_RETRY_EXHAUSTED`. Retry decisions are constrained by capability attempt limits. Secrets are redacted from persisted safe error summaries. These records describe the decision policy and do not guarantee provider or infrastructure recovery.


## Adaptive workflow fields in task responses

`GET /tasks/{task_id}` continues to return the persisted `plan`. In v0.15, `plan.workflow_intelligence` contains the resolved `ADAPTIVE_WORKFLOW_INTELLIGENCE_V1` policy: requested profile, assurance floor, effective profile, required gates, graph complexity, context status, bounded execution policy and escalation signals. `plan.last_scheduling_decision` records the latest critical-path batch selection. Failed plan nodes may include `dependency_recovery`, and the plan retains a bounded `dependency_recovery_history`.

These records are read-only execution explanations. Clients must not treat complexity signals, scheduling metadata or recovery recommendations as model truth assessments or mutate plan fields from the browser. The server validates the persisted workflow policy as part of plan validation.


## Canonical typed persistence and schema compatibility

The HTTP request/response surface remains backward-compatible where existing clients rely on prior aliases. Internal task, ownership, context, plan, capability, artifact, execution-result and assurance persistence now validates against versioned Pydantic contracts. Task updates use optimistic concurrency; stale writes conflict rather than silently overwrite newer state. Existing user responses preserve the legacy `id` alias while the canonical stored user record uses `user_id`.

The logical SQLite/PostgreSQL schema migration registry is at version 7 (schema v1–v5 are historical; v0.19 adds v6 for explicit tool grants; v0.20 adds v7 for object metadata, durable worker controls, quotas and data-lifecycle receipts). SQLite upgrades additively on Store initialization. PostgreSQL upgrades run under a transaction-scoped migration lock. Operators must take and verify a backup before deploying a new version. Unknown newer schema versions or changed applied migration definitions are rejected rather than guessed or destructively downgraded. PostgreSQL migration acceptance requires the live PostgreSQL integration suite.


## Tool registry, grants and brokered retrieval

`GET /capabilities` now returns a sanitized `tools` catalogue. Each entry is sourced from the active versioned `ToolManifest`; secret references are never exposed. Availability is deployment-specific (for example, `web_search` requires `TAVILY_API_KEY` or an injected provider). The catalogue is descriptive only and does not itself grant permission.

### Task-scoped consent

- `GET /tasks/{task_id}/tool-grants` lists the task owner's grant records.
- `POST /tasks/{task_id}/tool-grants` creates explicit consent. Request fields: `tool_id`, the exact full `scopes` declared by the manifest, `confirm: true`, optional `expires_in_seconds` (1 hour through 90 days; default 30 days) and an optional reason. Only registered `READ` tools can be granted by this endpoint. The stored grant pins tool ID, exact active version, scopes, owner, tenant, creation and expiry.
- `DELETE /tasks/{task_id}/tool-grants/{grant_id}` appends a revocation event; it does not rewrite the original grant.
- `GET /tasks/{task_id}/tool-actions` returns the task's hash-verified tool-action lifecycle records.

A grant is task-specific and does not imply permission for another task, tool version, scope or write operation. The broker rechecks the grant on every operation. Task ownership and tenant membership are derived from the authenticated principal and repository record, never from a request-body owner/tenant claim.

### Built-in read tools

- `POST /tasks/{task_id}/context/search` with `{"text":"..."}` invokes `web_search@1.1`. It requires an active `web_search:read` grant and a configured search adapter.
- `POST /tasks/{task_id}/context/fetch` with `{"text":"https://public.example/path"}` invokes `web_fetch@1.0`. It requires an active `web_fetch:read` grant. It only fetches public HTTP(S) content, validates every redirect target and resolved address, rejects private/local networks and credential-bearing URLs, bounds bytes and extracted text, and returns readable text with source provenance.

Both endpoints accept an optional `Idempotency-Key` header. If omitted, the server derives a deterministic key from the normalized read input. Search query text is not written into task events; event and action records use content hashes. Fetched page text is stored only as an explicitly selected untrusted source snapshot, with its URL, content hash, extraction status, retrieval timestamp and tool-action reference.

### Operation lifecycle and limits

All external tool calls pass through `ToolBroker.execute`. The broker checks the registry, current tool version, identity, tenant, persisted user grant, declared scope, supported task family, task/skill/intent permissions, schema, availability, rate and cost budgets, timeout and idempotency reservation. Tool actions persist `STARTED` and one terminal record: `SUCCEEDED`, `FAILED` or `UNKNOWN`. Successful read results may be cached against the idempotency key and request hash. A timeout is `UNKNOWN`, not proof of failure; an identical retry is blocked until a separately reviewed reconciliation path exists. Rate and cost reservations are durable and conservatively count attempts, including failed operations.

The Outcome Assurance Record includes a minimized tool-action and cost summary. The deterministic execution auditor checks action-ledger hashes, lifecycle transitions and exact persisted grant lineage (owner, task, tool/version, scopes, timing and revocation). Historical actions without a consent reference are `UNKNOWN` because v0.18 did not persist the same explicit grant evidence.

No write integration is enabled in v0.19. Even a future tool's `WRITE` manifest requires `approval_required`, a configured server-side exact-operation approval resolver, idempotency and read-back/reconciliation. A user grant to a tool does not equal approval of a particular write.


## Usage, durable execution and production persistence

`GET /usage` returns the current owner's metered counters plus effective limits. The baseline per-owner rolling daily ceilings are controlled by `PROBATUM_MAX_USER_JOB_ENQUEUES`, `PROBATUM_MAX_USER_MODEL_CALLS`, `PROBATUM_MAX_USER_MODEL_TOKENS` and `PROBATUM_MAX_USER_STORAGE_INGEST_BYTES`. `PUT /usage/limits` accepts only supported resource IDs and only permits a user to lower a platform ceiling. Model-call reservations occur before a provider call. Provider-reported token counts are preferred; when a provider omits usage, Probatum records a clearly labelled UTF-8-bytes-divided-by-four estimate. `storage_bytes` is an ingestion-byte budget over the configured window, not a live measurement of all retained object bytes.

`POST /skills/{skill_id}/tests` enqueues a `SKILL_TEST` job with the skill version and canonical manifest SHA-256. The worker verifies owner, source-task binding, version and manifest hash before running the pinned tests; a changed manifest cannot inherit results from an earlier test snapshot. The job status describes whether the test operation executed successfully; individual pass/fail results remain in the skill test report and control workflow approval.

Production PostgreSQL selection is by `PROBATUM_DB=postgresql://...`. PostgreSQL requires `psycopg[binary]`; production PostgreSQL also requires `PROBATUM_OBJECT_STORE=local` or `s3`. Local object storage must use a shared persistent volume available to API and workers. S3-compatible deployments require `boto3` and the `PROBATUM_S3_*` settings. Database and object-store backups must be taken as a coordinated set; see `docs/PRODUCTION_DEPLOYMENT_v0.20.md`.
