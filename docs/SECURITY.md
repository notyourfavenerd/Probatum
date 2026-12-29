# Security and Privacy Summary

This document summarizes the main security boundaries implemented in Probatum and identifies residual limits. It is not an independent penetration test or a production security certification.

## Identity and authorization

- Account sessions are persisted, revocable, and checked against server-side session state.
- Tasks are private by default. Workspace and project sharing are explicit and role-scoped.
- Resource ownership and tenant membership are rechecked in repository/API paths; frontend visibility is not an authorization control.
- Workspace membership and selected security events are recorded in hash-verified append-only application ledgers.

## Untrusted input and model boundaries

User requests, uploaded files, OCR output, retrieved webpages, search snippets, memory, model output, and generated artifacts are treated as untrusted content. They cannot register executable capabilities, create tool grants, change confirmed intent, or set final assurance disposition.

Provider credentials are supplied through environment or secret-file configuration. Supported logging/provider boundaries redact high-confidence credential patterns. This is a defense-in-depth measure, not a universal secret-discovery guarantee.

## Tool permissions

External tool calls pass through the application-owned tool registry and broker. The broker checks task ownership, exact tool/version, declared scopes, a persisted user grant, input schema, availability, and limits. Current built-in external integrations are bounded read-only operations. External write tools are not enabled.

## Upload and storage controls

Document ingestion checks supported file types, signatures, sizes, and structure. Production deployments should require malware scanning and use encrypted backing storage or S3-compatible server-side encryption. The local object-store adapter does not encrypt blob bytes itself. An environment flag that attests volume encryption is an operator statement, not an application encryption feature.

## Residual limitations

- Multi-factor authentication, enterprise SSO/SAML/OIDC, verified email, and CAPTCHA are not implemented in this alpha.
- Browser bearer tokens are held in `sessionStorage` and remain accessible to same-origin JavaScript. Preserve the strict content security policy and avoid unnecessary third-party scripts.
- Production TLS, reverse-proxy trust, cloud IAM, KMS lifecycle, backup confidentiality, storage encryption, host hardening, malware-signature freshness, and external provider policies must be validated in the actual deployment.
- Hash-chained application records can detect many unauthorized edits but are not an external immutable WORM ledger against a database superuser.
- Automated security tests do not replace an independent security review.

## Security test evidence

Relevant deterministic tests are in `tests/test_v021_security.py`, the tool broker tests in `tests/test_v019_tools.py`, and the ingestion/context suites. A CI workflow definition is not evidence that remote scans have run; reviewers should inspect actual CI results separately.
