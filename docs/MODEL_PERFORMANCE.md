# Model performance, routing and token budgets

This guide collects the model-routing, token-efficiency, task-budget and prompt-caching settings that affect Probatum's inference cost, throughput and resilience. Provider quotas and pricing change independently; always verify the current limits in the dashboard for the configured provider and model.

## 1. Model roles and fallback routing

Probatum routes model calls by role. `PRIMARY` handles intent and task production; `EVAL` handles evaluation and assurance support. The example configuration can use one provider credential for both roles while selecting different model IDs. A separate evaluator credential can be configured when independence is deliberately required.

An optional provider-neutral fallback can be configured for an OpenAI-compatible Chat Completions endpoint:

```dotenv
FALLBACK_BASE_URL=https://your-compatible-endpoint.example/v1
FALLBACK_API_KEY=your-secret-key
FALLBACK_MODEL=your-model-id
```

The adapter appends `/chat/completions` to the base URL. Do not include credentials, query parameters or fragments in the URL; use HTTPS outside local development. Optional compatibility settings are:

```dotenv
FALLBACK_AUTH_HEADER=Authorization
FALLBACK_AUTH_SCHEME=Bearer
FALLBACK_RESPONSE_FORMAT=json_object
FALLBACK_OUTPUT_PARAMETER=max_tokens
```

`FALLBACK_AUTH_SCHEME` may be empty when a provider expects the raw key. `FALLBACK_RESPONSE_FORMAT` accepts `json_object` or `json_schema`; use schema mode only when the endpoint and model support it. Probatum validates responses against its own typed contracts in either mode. `FALLBACK_OUTPUT_PARAMETER` accepts `max_tokens` or `max_completion_tokens`.

A single endpoint can serve both roles, with optional role-specific model IDs:

```dotenv
FALLBACK_MODEL=general-fallback-model
PRIMARY_FALLBACK_MODEL=production-fallback-model
EVAL_FALLBACK_MODEL=evaluation-fallback-model
```

The primary endpoint is attempted first. Fallback is bounded and is used only for retryable provider/network failures, an open provider circuit, or an unusable structured response after one bounded repair. Authentication failures and rejected requests do not silently fail over. If all fallback variables are absent, Probatum runs without fallback; partial configuration fails clearly. A fallback does not multiply quotas or guarantee uninterrupted inference. Providers that do not implement OpenAI-compatible Chat Completions require a dedicated adapter implementing the `Model` protocol.

Keep credentials in environment secrets or secret files, never in source control or endpoint URLs. Configure matching model settings for API and worker services.

## 2. Deterministic task decomposition and optional FAST model

Task-family workflow decomposition and complexity classification are deterministic by default and add no planner-model call. Complexity is classified locally as `SIMPLE`, `STANDARD`, `COMPLEX` or `HIGH_RISK`, using bounded task and source metadata. The decision is recorded in the task plan.

The optional FAST role uses the same OpenAI-compatible Chat Completions protocol:

```dotenv
FAST_BASE_URL=https://your-fast-compatible-endpoint.example/v1
FAST_API_KEY=your-fast-model-key
FAST_MODEL=your-small-fast-model
PROBATUM_FAST_MAX_OUTPUT_TOKENS=4096
```

All three FAST settings are required together. If none are configured, no FAST route is created; partial configuration fails clearly. FAST is separate from the generic `FALLBACK_*` route.

FAST may be used for short (800 characters or fewer), locally classified simple, low-risk intent drafts and eligible outline steps for standard-assurance research-report or structured-document-analysis tasks. It is not used for evidence extraction, software review, final report writing, content transformation, project planning, reasoning answers or assurance/reviewer calls. High-impact and complex requests use the standard/evaluation roles. Retryable FAST errors may fall back to the standard model; authentication and rejected-request failures do not silently switch. For HTTP 429, Probatum does not immediately retry the same provider host.

A smaller model does not inherently reduce input-token count or TPM consumption. A distinct provider may distribute traffic across independent quotas, but model quality and provider limits must be checked separately. All calls remain subject to task and tenant metering.

## 3. Per-task model budgets

Probatum forecasts expected model work from the confirmed brief, reviewed plan, task family, assurance profile and bounded source sizes. The forecast includes logical calls, expected review calls, approximate input/output tokens and a bounded reserve for retries/repair.

The forecast is approximate: current estimates use bounded character counts divided by four, while tokenization varies by model, provider, language and serialization. Provider-reported usage is authoritative when available. Before a request is sent, Probatum checks whether its estimated input fits the task's remaining allowance. Once a task or tenant ceiling is exhausted, additional calls are blocked; a hard task limit produces a `LIMITED` outcome rather than a false completion. Required workflow nodes, validators, assurance checks and human approvals are not silently removed to fit a budget.

Hard per-task ceilings are configured with:

- `PROBATUM_TASK_MAX_MODEL_CALLS`
- `PROBATUM_TASK_MAX_MODEL_TOKENS`
- `PROBATUM_TASK_MAX_PARALLELISM`

The plan may apply a lower task-specific ceiling but cannot exceed these maxima. Intent and context calls made before durable execution are charged to the same task budget. Usage attribution records request counts and provider-reported token totals where available; prompts, source text and model outputs are not stored in usage attribution.

## 4. Compact prompts and free-tier safeguards

HTTP 429 can indicate RPM, TPM, concurrency, daily quota or billing exhaustion. Identify the specific limit from the provider response or dashboard before changing configuration.

Probatum reduces avoidable input and request load by:

- selecting a bounded set of relevant source excerpts before model calls;
- using the confirmed task outcome and criteria rather than repeatedly sending the raw request;
- avoiding duplicate contract fields and duplicate JSON schemas;
- repairing malformed responses with the generated output and concise validation errors rather than resending the entire source-heavy prompt;
- batching evidence-support checks to reduce repeated fixed prompt overhead;
- limiting immediate retries against a provider that has already returned HTTP 429; and
- defaulting to one in-flight model operation per task.

Research and document-extraction source excerpts are bounded to at most eight sources and 1,800 characters per source. Context sufficiency is bounded to a 34,000-character prompt, at most 80 candidate sources and up to two 250-character excerpts per criterion. Source selection is lexical and preserves exact passages; it is not a semantic summary. Source IDs remain attached, and omitted material is disclosed as not reviewed.

Long-form transformation is an intentional exception: full source content may be needed to preserve meaning, numbers, caveats and citations. Do not trim material in ways that weaken fidelity or required assurance.

A conservative starting profile for strict free-tier limits is:

```dotenv
PROBATUM_PROVIDER_MAX_ATTEMPTS=1
PROBATUM_FALLBACK_MAX_ATTEMPTS=1
PROBATUM_TASK_MAX_PARALLELISM=1
PROBATUM_ENABLE_LLM_PLANNER=0
PROBATUM_ENABLE_SEMANTIC_CONTEXT=0
PROBATUM_ENABLE_MEMORY_CONFLICT_REVIEW=0
PROBATUM_AGENT_MAX_SEARCHES=2
PROBATUM_AGENT_MAX_ROUNDS=1
```

This profile reduces retries, concurrency bursts and optional model calls. It may make tasks slower, limit autonomous research and reduce optional review coverage. It does not turn off required assurance checks. Reducing output-token limits does not reduce input tokens and may truncate deliverables. Prompt optimization cannot remove a hard daily quota.

## 5. Shared task context and provider prompt caching

Probatum builds a compact confirmed-task context once per task/spec version and reuses it across capability calls in the worker process. The process-local LRU is bounded (256 entries by default) and holds only the confirmed brief and guardrails. Its key includes the task ID and a digest of the confirmed spec/contract; changed task specifications receive a new context entry.

The stable task prefix appears before capability-specific instructions. Dynamic findings and source excerpts remain in the user message, preserving their untrusted-data boundary. Uploaded documents, retrieved source text, search results, credentials and model outputs are not stored in this cache. Source text is reloaded through task-scoped storage and current permission/revocation checks for each capability call.

The default is:

```dotenv
PROBATUM_PROMPT_CACHE_MODE=auto
```

This keeps a stable prefix without sending provider-specific cache parameters. Providers may automatically cache matching prefixes when their model, minimum-prefix-size, TTL and routing requirements are met; a cache hit is not guaranteed.

For an Anthropic-compatible Chat Completions endpoint that explicitly documents support for per-block `cache_control`, operators may opt in:

```dotenv
PROBATUM_PROMPT_CACHE_MODE=anthropic_explicit
PROBATUM_PROMPT_CACHE_TTL=5m
```

A one-hour TTL should be selected only after checking provider support and cache-write pricing. Some gateways also support sticky cache/session routing fields, but these are not part of the universal Chat Completions contract. Enable only when the configured endpoint documents support:

```dotenv
PROBATUM_PROMPT_CACHE_SESSION_FIELD=session_id
# or
PROBATUM_PROMPT_CACHE_SESSION_FIELD=prompt_cache_key
```

The session value is an opaque task/owner-scoped hash, not a raw task or owner identifier. Role-specific overrides are available through `PROBATUM_PRIMARY_PROMPT_CACHE_MODE`, `PROBATUM_EVAL_PROMPT_CACHE_MODE` and the corresponding session-field/TTL variables. `off` disables Probatum's explicit markers and provider-specific session fields but cannot disable provider-managed implicit caching.

Prompt caching is not the same as sending fewer tokens. The stable prefix is still included in API requests, and cached tokens may still count toward provider TPM limits. Caching can reduce repeated prompt processing, latency and sometimes billed input cost when the provider reports a cache hit; it does not guarantee reduced raw input-token counts.

## 6. Measuring actual usage

Use the Usage screen and provider dashboard. Compare the same representative task using the same provider/model before and after a change. Inspect:

- input tokens and output tokens;
- cached input tokens (a subset of input tokens, not an additional total);
- cache-write tokens;
- model request count and retry/fallback activity; and
- RPM, TPM, concurrency and daily-quota errors.

Provider usage metadata is preferred. If a provider omits the input/output breakdown, Probatum must not present a guessed split as measured usage. Cache reads/writes should be shown only when reported by the provider; missing metadata is not evidence of a cache hit. Compare actual provider-reported usage rather than character counts, since tokenization varies.

Provider references:

- [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)
- [Anthropic prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)

