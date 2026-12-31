# Dependencies and Provider Integrations

This page identifies the external packages and services needed to run the source in this repository. Exact allowed package ranges are declared in `requirements.txt`, `requirements-dev.txt`, and `requirements-ocr.txt`; use the package metadata for the installed version when preparing a license inventory.

## Python runtime packages

| Package | Purpose in Probatum |
|---|---|
| FastAPI | HTTP API and application routing |
| Uvicorn | ASGI application server |
| Pydantic | Typed request, response, and domain validation |
| python-multipart | Multipart document uploads |
| pypdf | PDF text and page extraction |
| python-docx | DOCX ingestion |
| python-pptx | PPTX ingestion |
| openpyxl | XLSX ingestion |
| defusedxml | Hardened XML parsing support |
| psycopg | Optional PostgreSQL adapter |
| boto3 | Optional S3-compatible object storage adapter |
| python-dotenv | Loading local `.env` configuration via Uvicorn |

Development dependencies include pytest, httpx, and reportlab. The optional OCR requirements include PyMuPDF, pytesseract, and Pillow; the Tesseract system binary must also be installed. Production container configuration includes ClamAV for malware scanning.

## Model routing and external providers

Probatum uses a role-aware model router rather than requiring one credential per agent:

- `PRIMARY` handles intent and task production. The example configuration uses Groq through its OpenAI-compatible Chat Completions endpoint.
- `EVAL` handles evaluation and assurance support. It may use a lighter model at the same endpoint/key by setting `EVAL_MODEL`; a separate `EVAL_API_KEY` and `EVAL_BASE_URL` remain supported when an independent evaluator is deliberately configured.
- An optional, provider-neutral fallback can use any OpenAI-compatible Chat Completions endpoint. Configure `FALLBACK_BASE_URL`, `FALLBACK_API_KEY`, and `FALLBACK_MODEL`. The adapter appends `/chat/completions` to the base URL. `FALLBACK_AUTH_HEADER` and `FALLBACK_AUTH_SCHEME` configure authentication (defaults: `Authorization` and `Bearer`). `FALLBACK_RESPONSE_FORMAT` accepts `json_object` or `json_schema`; select schema mode only when the chosen provider and model support the OpenAI-style JSON Schema response format. `FALLBACK_OUTPUT_PARAMETER` accepts `max_tokens` or `max_completion_tokens`. Optional `PRIMARY_FALLBACK_MODEL` and `EVAL_FALLBACK_MODEL` allow different model IDs at the same fallback endpoint. A single fallback credential is shared between model roles unless the deployment supplies a different adapter configuration in a future extension.

The router tries the assigned role model first. It applies bounded exponential backoff with jitter and respects `Retry-After` within the configured ceiling. It uses the fallback only for retryable conditions such as HTTP 408/425/429, provider 5xx, network failure, an open circuit, or a structured response that remains invalid after one bounded same-provider repair. It does not mask invalid credentials or rejected requests. The fallback is bounded to one configured endpoint and is not a guarantee of uninterrupted or unlimited inference. A failed logical operation still records any provider-reported token/cost usage from earlier successful responses or fallback attempts; failed calls without usage metadata are not assigned guessed token counts. Provider quotas, pricing and context limits depend on the configured service and model; consult that provider's current documentation.

The current HTTP adapter supports OpenAI-compatible Chat Completions APIs. Providers that use a different request/response protocol, tool-call representation, or authentication mechanism outside the configurable header/scheme require a dedicated adapter implementing the `Model` interface. This is an explicit compatibility boundary; the router itself does not contain provider-specific model IDs, hostnames, account identifiers or capability allowlists.

Provider references for the example primary: [Groq supported models](https://console.groq.com/docs/models) and [Groq Console](https://console.groq.com/keys).

`PROBATUM_*_MAX_OUTPUT_TOKENS` settings cap generation length for each role. Provider-reported token usage is preferred; successful responses without usage metadata receive an explicitly labelled estimate. Usage reported by a provider is retained across retries, schema repair, and fallback, including when the overall operation ultimately fails. Failed calls without provider usage are not assigned invented token counts. Routing metadata records every provider/model that contributed reported usage and whether fallback was used. The model-call budget counts one logical Probatum operation, while token and cost usage are attributed to each provider/model that incurred it.

Embeddings, optional blind review, and optional panel review remain separately configurable. Do not use the same fallback model as a purported independent blind reviewer: if producer and evaluator converge on the same model, Probatum records that independence limitation.
