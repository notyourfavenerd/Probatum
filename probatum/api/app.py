"""HTTP API. Run: uvicorn --factory probatum.api:create_app"""
import asyncio
import ipaddress
import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, UploadFile, File as UploadFileField
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from probatum.api.schemas import (Confirm, File, Finalize, Login, MemoryCreate, MemoryUpdate,
                             MemorySearch, MemoryConflictResolution, Name, Register, RunOpts,
                             ProjectSourceCreate, ContextRetrieve, ReviewCreate, ReviewDecision, TaskPause, SourceRevocation,
                             ToolGrantCreate, ToolGrantRevoke, DeleteAccountData, UsageLimitUpdate,
                             PasswordRecovery, PasswordChange, RecoveryCodeRotation, TenantMemberAdd,
                             TenantMemberRole, TaskSharing, ProjectMemberAdd)
from probatum.api.auth import AuthManager, owner_id
from probatum.api.limits import BodyLimit
from probatum.api.messages import plain_message
from probatum.context.research_agent import research
from probatum.kernel.budget import BudgetedModel
from probatum.security.secrets import load_secret, redact_text
from probatum.security.logging import install_secret_redaction
from probatum.observability.context import new_context, use_context
from probatum.observability.logging import JsonLogFormatter
from probatum.observability.metrics import metrics
from probatum.observability.tracing import span
from probatum.observability.alerts import alerts
from probatum.kernel.provider_health import provider_health
from probatum.assurance.controller import Assurance
from probatum.context.manager import Context, LimitReached
from probatum.context.memory import MemoryManager
from probatum.context.embeddings import OpenAICompatibleEmbeddings
from probatum.context.source_index import SourceRetriever
from probatum.reviews.service import ReviewManager
from probatum.contracts import Text
from probatum.contracts.domain import ToolGrant
from probatum.intent.intake import Intake
from probatum.kernel.llm import HttpModel, Model, ModelError, model_from_env, optional_model_from_env
from probatum.kernel.state import IllegalTransition
from probatum.kernel.store import Conflict, StorageLimitExceeded, Store
from probatum.skills import NotReady, build_manifest, public_view, run_tests, validate_manifest
from probatum.tools.search import Search, SearchError, Tavily
from probatum.tools.broker import ToolBroker
from probatum.tools.registry import ToolNotFound
from probatum.workers.service import TaskWorker, TracedModel


def create_app(model: Model | None = None, db: str | None = None, token: str | None = None,
               search: Search | None = None, evaluator: Model | None = None,
               inline_jobs: bool | None = None, planner_enabled: bool | None = None,
               blind_evaluator: Model | None = None, web_fetcher=None,
               fast_model: Model | None = None) -> FastAPI:
    production = os.environ.get("PROBATUM_ENV", os.environ.get("ENVIRONMENT", "")).strip().lower() == "production"
    token = token if token is not None else load_secret("PROBATUM_TOKEN")
    auth_secret = load_secret("PROBATUM_AUTH_SECRET")
    if token and len(token) < 16:
        raise RuntimeError("PROBATUM_TOKEN must be at least 16 characters, or unset")
    if production and token:
        raise RuntimeError("legacy PROBATUM_TOKEN mode is disabled in production; use account sessions")
    if production and len(auth_secret) < 32:
        raise RuntimeError("production requires PROBATUM_AUTH_SECRET with at least 32 characters")
    if production and os.environ.get("PROBATUM_REQUIRE_MALWARE_SCAN", "0") != "1":
        raise RuntimeError("production requires PROBATUM_REQUIRE_MALWARE_SCAN=1")
    allowed_origins = [item.strip() for item in os.environ.get("PROBATUM_CORS_ORIGINS", "").split(",") if item.strip()]
    allowed_hosts = [item.strip() for item in os.environ.get("PROBATUM_ALLOWED_HOSTS", "").split(",") if item.strip()]
    if "*" in allowed_origins and production:
        raise RuntimeError("wildcard CORS is not permitted in production")
    if "*" in allowed_hosts and production:
        raise RuntimeError("wildcard PROBATUM_ALLOWED_HOSTS is not permitted in production")
    if production and not allowed_hosts:
        raise RuntimeError("production requires explicit PROBATUM_ALLOWED_HOSTS values")
    if len(token) < 16 and len(auth_secret) < 32:
        raise RuntimeError("set PROBATUM_TOKEN (16+ chars for demo access) or PROBATUM_AUTH_SECRET (32+ chars for account sessions). "
                           "A .env file is not read automatically: start uvicorn with --env-file .env")
    database_url = db or os.environ.get("PROBATUM_DB", "probatum.db")
    if production and not str(database_url).startswith(("postgres://", "postgresql://")):
        raise RuntimeError("production requires PostgreSQL via PROBATUM_DB; SQLite is for local/test use")
    store = Store(database_url)
    auth = AuthManager(store, token, auth_secret or None)
    primary = TracedModel(model or model_from_env("PRIMARY"))
    # Model calls made by API requests count against the same quotas as worker calls.
    # The worker wraps `primary` itself, so it must not receive this metered proxy.
    api_model = BudgetedModel(store, primary)
    fast_model = fast_model or (optional_model_from_env("FAST") if model is None else None)
    fast_api_model = BudgetedModel(store, TracedModel(fast_model)) if fast_model else None
    intake = Intake(store, api_model, fast_model=fast_api_model)
    # Platform operators, not workspace admins. Empty means nobody.
    admin_ids = frozenset(x.strip() for x in os.environ.get("PROBATUM_ADMIN_USER_IDS", "").split(",") if x.strip())
    tavily_key = load_secret("TAVILY_API_KEY")
    if search is None and tavily_key:
        search = Tavily(tavily_key)
    context_model = api_model if os.environ.get("PROBATUM_ENABLE_SEMANTIC_CONTEXT", "0") == "1" else None
    memory_embedder = OpenAICompatibleEmbeddings.from_env()
    memory_conflict_model = api_model if os.environ.get("PROBATUM_ENABLE_MEMORY_CONFLICT_REVIEW", "0") == "1" else None
    configured_broker = ToolBroker(store, search, fetcher=web_fetcher) if web_fetcher is not None else None
    ctx = Context(store, search, tool_broker=configured_broker, context_model=context_model)
    if evaluator is None:
        evaluator = model_from_env("EVAL") if (load_secret("EVAL_API_KEY") or os.environ.get("EVAL_MODEL", "").strip()) else primary
    if blind_evaluator is None and load_secret("BLIND_API_KEY"):
        blind_evaluator = HttpModel.from_env("BLIND")
    support_panel_evaluator = HttpModel.from_env("PANEL") if load_secret("PANEL_API_KEY") else None
    assurer = Assurance(store, primary, evaluator, blind_evaluator, support_panel_evaluator)
    if planner_enabled is None:
        planner_enabled = os.environ.get("PROBATUM_ENABLE_LLM_PLANNER", "0") == "1"
    worker = TaskWorker(store, primary, evaluator, blind_evaluator,
                        planner_enabled=planner_enabled,
                        support_panel_evaluator=support_panel_evaluator, fast_model=fast_model)
    # Injected models are used by tests/local harnesses; production deployments
    # default to a separate durable worker process.
    if inline_jobs is None:
        inline_jobs = bool(model is not None or os.environ.get("PROBATUM_INLINE_JOBS") == "1")
    running: set[str] = set()
    start_lock = threading.Lock()
    skill_lock = threading.Lock()  # every read-then-save of a workflow manifest holds this
    web = Path(__file__).parent / "static"

    app = FastAPI()
    install_secret_redaction()
    if os.environ.get("PROBATUM_LOG_FORMAT", "").strip().lower() == "json":
        import logging
        for handler in logging.getLogger().handlers:
            handler.setFormatter(JsonLogFormatter())
    if allowed_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    if allowed_origins:
        app.add_middleware(CORSMiddleware, allow_origins=allowed_origins,
                           allow_credentials=True, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                           allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
                           max_age=600)

    @app.middleware("http")
    async def observability_context(request: Request, call_next):
        # Accept only bounded opaque IDs; invalid or oversized values are replaced.
        context = new_context(
            correlation_id=request.headers.get("x-correlation-id"),
            trace_id=request.headers.get("x-probatum-trace-id"),
        )
        with use_context(context), span("api.request"):
            response = await call_next(request)
            response.headers["X-Correlation-ID"] = context.correlation_id
            response.headers["X-Probatum-Trace-ID"] = context.trace_id
            return response

    @app.middleware("http")
    async def request_metrics(request: Request, call_next):
        import time
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            route = request.scope.get("route")
            route_name = getattr(route, "path", "other")
            method = request.method if request.method in {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"} else "OTHER"
            metrics.increment("http_requests_total", method=method, status_class="5xx", route="other")
            metrics.observe("http_request_duration_seconds", time.monotonic() - started, method=method, route="other")
            raise
        route = request.scope.get("route")
        # Route names are intentionally collapsed to a single bounded label.
        method = request.method if request.method in {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"} else "OTHER"
        status_class = f"{response.status_code // 100}xx"
        if status_class not in {"2xx", "3xx", "4xx", "5xx"}:
            status_class = "5xx"
        metrics.increment("http_requests_total", method=method, status_class=status_class, route="other")
        metrics.observe("http_request_duration_seconds", time.monotonic() - started, method=method, route="other")
        if response.status_code in {401, 403}:
            alert = alerts.emit("security_event", severity="info", fingerprint=f"{method}:{response.status_code}",
                                details={"component":"api_auth", "status":response.status_code})
            if alert: store.record_operational_alert(alert.__dict__)
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
        response.headers.setdefault("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'")
        # Browsers must recheck page files, or an update can stay hidden behind a cached copy.
        if request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        if request.url.path not in {"/health", "/ready"} and not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "private, no-store")
        if production:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.url.path.startswith("/auth/") or request.url.path == "/me":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    ingest_lock = asyncio.Lock()  # one document at a time, as before, but off the event loop

    async def parse_off_loop(function, *args, **kwargs):
        async with ingest_lock:
            return await run_in_threadpool(function, *args, **kwargs)

    r = APIRouter(dependencies=[Depends(auth.dependency())])

    def require_platform_admin(request: Request):
        if owner_id(request) not in admin_ids:
            raise HTTPException(403, "platform admin permission required")

    @r.get("/internal/ops", dependencies=[Depends(require_platform_admin)])
    def operational_snapshot():
        jobs = store.operational_job_snapshot(int(os.getenv("PROBATUM_STUCK_TASK_SECONDS", "900")))
        for provider, state in provider_health.snapshot().items():
            if state.get("status") == "OPEN":
                alert = alerts.emit("provider_outage", severity="critical", fingerprint=provider, details={"component":provider})
                if alert: store.record_operational_alert(alert.__dict__)
        if jobs["expired_leases"]:
            metrics.increment("probatum_events_total", event="worker_failure", result="failure")
            alert = alerts.emit("expired_lease", severity="critical", fingerprint="queue", details={"count":jobs["expired_leases"]})
            if alert: store.record_operational_alert(alert.__dict__)
        if jobs["oldest_running_seconds"] is not None and jobs["oldest_running_seconds"] > jobs["stuck_after_seconds"]:
            alert = alerts.emit("stuck_task", severity="warning", fingerprint="running-jobs", details={"age_seconds":int(jobs["oldest_running_seconds"])})
            if alert: store.record_operational_alert(alert.__dict__)
        if jobs["queue_backlog"] >= int(os.getenv("PROBATUM_QUEUE_BACKLOG_ALERT_THRESHOLD", "100")):
            metrics.increment("probatum_events_total", event="queue_backlog", result="failure")
            alert = alerts.emit("queue_backlog", severity="warning", fingerprint="queue", details={"count":jobs["queue_backlog"]})
            if alert: store.record_operational_alert(alert.__dict__)
        return {"metrics": metrics.render_prometheus(), "providers": provider_health.snapshot(),
                "jobs": jobs, "workers": store.worker_health(), "alerts": store.operational_alerts(),
                "note": "Metrics, provider health and alerts are process-local; queue/worker aggregates are read from durable storage. Ship logs/metrics centrally for multi-replica aggregation."}

    @r.get("/internal/alerts", dependencies=[Depends(require_platform_admin)])
    def operational_alerts():
        return {"alerts": store.operational_alerts()}


    def memory_service(request: Request) -> MemoryManager:
        return MemoryManager(store, owner_id(request), memory_embedder, memory_conflict_model)

    def source_retriever(request: Request) -> SourceRetriever:
        return SourceRetriever(store, owner_id(request), memory_embedder)

    def review_service(request: Request) -> ReviewManager:
        return ReviewManager(store, owner_id(request))

    def require_task_role(request: Request, task_id: str, minimum_role: str = "MEMBER") -> dict:
        return store.authorize_task(task_id, owner_id(request), minimum_role)

    # Set only when every request arrives through a proxy that overwrites this
    # header (Railway's public edge: X-Real-IP). Unset, clients could forge it.
    client_ip_header = os.environ.get("PROBATUM_CLIENT_IP_HEADER", "").strip()

    def request_client_ip(request: Request) -> str:
        if client_ip_header:
            try:
                return str(ipaddress.ip_address(request.headers.get(client_ip_header, "").strip()))
            except ValueError:
                pass  # missing or not a single address: use the connecting peer
        return request.client.host if request.client else "unknown"

    def request_user_agent(request: Request) -> str:
        return request.headers.get("user-agent", "")[:512]

    for error, code in ((KeyError, 404), (ToolNotFound, 404), (PermissionError, 403), (Conflict, 409), (IllegalTransition, 409), (ValidationError, 409),
                        (ValueError, 422), (LimitReached, 429), (StorageLimitExceeded, 429), (NotReady, 409)):
        app.add_exception_handler(error, lambda _r, e, code=code: JSONResponse({"error": redact_text(str(e))}, code))

    @app.exception_handler(RequestValidationError)
    async def safe_validation_error(_request: Request, exc: RequestValidationError):
        # Pydantic v2 validation errors can contain the rejected input; never
        # echo passwords, recovery codes, access tokens or uploaded data.
        return JSONResponse({"detail": [{"loc": list(item.get("loc", ())),
            "msg": redact_text(plain_message(item)),
            "type": item.get("type", "value_error")} for item in exc.errors()]}, status_code=422)

    @app.get("/health")
    def health():
        try:
            storage = store.health_check()
            return {**storage, "execution_mode": "inline" if inline_jobs else "durable_worker",
                    "worker_required": not inline_jobs}
        except Exception as exc:
            return JSONResponse({"ok": False, "backend": store.backend,
                                 "error": type(exc).__name__}, status_code=503)

    @app.get("/ready")
    def ready():
        try:
            storage = store.health_check()
            workers = store.worker_health()
            ready_workers = [w for w in workers if w["status"] == "READY"]
            if not inline_jobs and store.backend == "postgresql" and not ready_workers:
                return JSONResponse({"ok": False, "database": storage, "workers": workers,
                                     "reason": "no healthy durable worker has registered"}, status_code=503)
            return {"ok": True, "database": storage, "workers": workers,
                    "worker_count": len(ready_workers)}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": type(exc).__name__}, status_code=503)

    @app.post("/auth/register")
    def register(body: Register, request: Request):
        user, session, recovery_codes = auth.register(body.email, body.password,
            request_client_ip(request), request_user_agent(request))
        return {"user": user, "access_token": session, "token_type": "Bearer",
                "expires_in": 43200, "recovery_codes": recovery_codes,
                "recovery_codes_notice": "These codes are shown once. Store them securely; Probatum cannot display them again."}

    @app.post("/auth/login")
    def login(body: Login, request: Request):
        user, session = auth.login(body.email, body.password,
            request_client_ip(request), request_user_agent(request))
        return {"user": user, "access_token": session, "token_type": "Bearer", "expires_in": 43200}

    @app.post("/auth/recover", status_code=202)
    def recover_password(body: PasswordRecovery, request: Request):
        # Same response for unknown accounts, incorrect codes and successful
        # recovery prevents an account-enumeration oracle.
        auth.recover(body.email, body.recovery_code, body.new_password, request_client_ip(request))
        return {"accepted": True, "message": "If the account and recovery code are valid, the password has been reset. You can now sign in."}

    @r.post("/auth/logout")
    def logout(request: Request):
        session_id = getattr(request.state, "session_id", None)
        if session_id:
            store.revoke_session(session_id, owner_id(request))
        return {"logged_out": True}

    @r.get("/auth/sessions")
    def list_account_sessions(request: Request):
        uid = owner_id(request)
        if uid == "local-user":
            return {"items": []}
        return {"items": store.list_sessions(uid), "current_session_id": getattr(request.state, "session_id", None)}

    @r.delete("/auth/sessions/{session_id}")
    def revoke_account_session(session_id: str, request: Request):
        uid = owner_id(request)
        if uid == "local-user":
            raise PermissionError("session management requires an account session")
        changed = store.revoke_session(session_id, uid)
        if not changed:
            raise KeyError(session_id)
        return {"revoked": True, "session_id": session_id}

    @r.post("/auth/logout-all")
    def logout_all_sessions(request: Request):
        uid = owner_id(request)
        if uid == "local-user":
            raise PermissionError("session management requires an account session")
        count = store.revoke_all_sessions(uid)
        return {"revoked_count": count, "logged_out": True}

    @r.post("/auth/password")
    def change_account_password(body: PasswordChange, request: Request):
        uid = owner_id(request)
        if uid == "local-user":
            raise PermissionError("password changes require an account session")
        auth.change_password(uid, body.current_password, body.new_password)
        return {"changed": True, "sessions_revoked": True, "message": "Sign in again using the new password."}

    @r.post("/auth/recovery-codes/rotate")
    def rotate_recovery_codes(body: RecoveryCodeRotation, request: Request):
        uid = owner_id(request)
        if uid == "local-user":
            raise PermissionError("recovery codes require an account session")
        codes = auth.rotate_recovery_codes(uid, body.current_password)
        return {"recovery_codes": codes, "notice": "Previous codes are invalid. Store these new codes securely; they are shown once."}

    @r.get("/tenants")
    def list_tenants(request: Request):
        return {"items": store.tenant_memberships_for_user(owner_id(request))}

    @r.get("/tenants/{tenant_id}/members")
    def list_tenant_members(tenant_id: str, request: Request):
        return {"items": store.tenant_members(tenant_id, owner_id(request))}

    @r.post("/tenants/{tenant_id}/members", status_code=201)
    def add_tenant_member(tenant_id: str, body: TenantMemberAdd, request: Request):
        return store.add_tenant_member(tenant_id, owner_id(request), body.email, body.role)

    @r.patch("/tenants/{tenant_id}/members/{member_id}")
    def update_tenant_member(tenant_id: str, member_id: str, body: TenantMemberRole, request: Request):
        return store.update_tenant_member_role(tenant_id, owner_id(request), member_id, body.role)

    @r.delete("/tenants/{tenant_id}/members/{member_id}")
    def remove_tenant_member(tenant_id: str, member_id: str, request: Request):
        store.remove_tenant_member(tenant_id, owner_id(request), member_id)
        return {"removed": True, "user_id": member_id}

    @r.get("/tenants/{tenant_id}/security-events")
    def list_security_events(tenant_id: str, request: Request):
        return {"items": store.security_events(tenant_id, owner_id(request))}

    @r.get("/tenants/{tenant_id}/membership-events")
    def list_tenant_membership_events(tenant_id: str, request: Request):
        return {"items": store.tenant_membership_events(tenant_id, owner_id(request))}

    @r.get("/me")
    def me(request: Request):
        uid = owner_id(request)
        return store.user_by_id(uid) or {"id": uid, "email": None, "mode": "legacy-demo"}

    @r.get("/capabilities")
    def capabilities(task_family: str | None = None):
        from probatum.orchestration.registry import capability_catalogue
        from probatum.tools.broker import ToolBroker
        from probatum.kernel.task_families import TASK_FAMILIES, catalogue as family_catalogue
        if task_family is not None and task_family not in TASK_FAMILIES:
            raise HTTPException(status_code=422, detail=f"unsupported task family: {task_family}")
        return {"capabilities": capability_catalogue(task_family), "task_families": family_catalogue(),
                "selected_task_family": task_family, "tools": ctx.tool_broker.public_catalogue(task_family)}

    @r.get("/task-families")
    def task_families():
        from probatum.kernel.task_families import catalogue as family_catalogue
        return {"items": family_catalogue()}

    @r.get("/memory/capabilities")
    def memory_capabilities():
        return {"configured_retrieval_method": "HYBRID_EMBEDDING_BM25" if memory_embedder else "BM25_LEXICAL_FALLBACK",
                "embedding_configured": bool(memory_embedder),
                "embedding_provider": memory_embedder.identity if memory_embedder else None,
                "provider_health": "NOT_CHECKED",
                "conflict_review_enabled": bool(memory_conflict_model),
                "freshness_tracking": True, "provenance_tracking": True}

    @r.get("/memory")
    def list_memory(request: Request, scope: str | None = None, include_stale: bool = False, scope_ref: str | None = None):
        return {"items": memory_service(request).list(scope, include_stale, scope_ref)}

    @r.post("/memory/search")
    def search_memory(body: MemorySearch, request: Request):
        return memory_service(request).search(body.query, body.limit, tuple(body.scopes), body.scope_refs)

    @r.get("/memory/conflicts")
    def list_memory_conflicts(request: Request, include_resolved: bool = False):
        return {"items": memory_service(request).conflicts(include_resolved)}

    @r.post("/memory/conflicts/{conflict_id}/resolve")
    def resolve_memory_conflict(conflict_id: str, body: MemoryConflictResolution, request: Request):
        return memory_service(request).resolve_conflict(conflict_id, body.resolution)

    @r.post("/memory")
    def create_memory(body: MemoryCreate, request: Request):
        return memory_service(request).create(body.label, body.content, body.scope, body.tags,
            source_task_id=body.source_task_id, expires_at=body.expires_at, scope_ref=body.scope_ref,
            freshness_ttl_days=body.freshness_ttl_days, source_hash=body.source_hash)

    @r.get("/memory/{memory_id}")
    def get_memory(memory_id: str, request: Request):
        return memory_service(request).get(memory_id)

    @r.patch("/memory/{memory_id}")
    def update_memory(memory_id: str, body: MemoryUpdate, request: Request):
        return memory_service(request).update(memory_id, **{
            k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k in ("expires_at", "freshness_ttl_days")})

    @r.post("/memory/{memory_id}/revalidate")
    def revalidate_memory(memory_id: str, request: Request):
        return memory_service(request).revalidate(memory_id)

    @r.delete("/memory/{memory_id}")
    def delete_memory(memory_id: str, request: Request):
        memory_service(request).delete(memory_id)
        return {"deleted": True, "id": memory_id}

    @r.get("/projects")
    def list_project_libraries(request: Request):
        """Return only project references available to the authenticated user."""
        return {"items": store.list_project_libraries(owner_id(request))}

    @r.post("/projects/{project_ref}/sources")
    def add_project_source(project_ref: str, body: ProjectSourceCreate, request: Request):
        import hashlib, re
        from pathlib import PurePath
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref):
            raise ValueError("project_ref must contain only letters, numbers, dot, underscore, colon or hyphen")
        filename = PurePath(body.filename).name
        if not filename.lower().endswith((".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".xml", ".toml", ".ini", ".sql", ".sh")):
            raise ValueError("unsupported project-source file type")
        from probatum.context.manager import INJECTION, MAX_CHARS
        text = body.text[:MAX_CHARS]
        flags = ["possible_injection"] if INJECTION.search(text) else []
        digest = hashlib.sha256(text.encode()).hexdigest()
        import uuid
        item = store.add_project_source("ps_" + uuid.uuid4().hex[:20], owner_id(request), project_ref,
                                        "project_file", filename, digest, text, "user_provided",
                                        "TRUNCATED" if len(body.text) > MAX_CHARS else "OK", flags,
                                        {"filename": filename, "origin": "USER_UPLOADED", "truncated": len(body.text) > MAX_CHARS})
        return {k: v for k, v in item.items() if k != "text"}

    @r.get("/projects/{project_ref}/sources")
    def list_project_sources(project_ref: str, request: Request):
        return {"project_ref": project_ref,
                "items": [{k: v for k, v in item.items() if k != "text"}
                          for item in store.project_sources(owner_id(request), project_ref, include_text=False)]}

    @r.get("/projects/{project_ref}/members")
    def list_project_members(project_ref: str, request: Request):
        uid = owner_id(request)
        return {"items": store.project_memberships(uid, uid, project_ref)}

    @r.post("/projects/{project_ref}/members", status_code=201)
    def grant_project_member(project_ref: str, body: ProjectMemberAdd, request: Request):
        uid = owner_id(request)
        return store.grant_project_membership(uid, uid, project_ref, body.email, body.role)

    @r.delete("/projects/{project_ref}/members/{member_id}")
    def revoke_project_member(project_ref: str, member_id: str, request: Request):
        uid = owner_id(request)
        changed = store.revoke_project_membership(uid, uid, project_ref, member_id)
        if not changed:
            raise KeyError(member_id)
        return {"revoked": True, "user_id": member_id, "project_ref": project_ref}

    @r.post("/projects/{project_ref}/sources/pdf")
    async def add_project_pdf(project_ref: str, request: Request, upload: UploadFile = UploadFileField(...)):
        """Legacy PDF route; delegate to the same scanner/quarantine pipeline as generic uploads."""
        import re
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref):
            raise ValueError("project_ref must contain only letters, numbers, dot, underscore, colon or hyphen")
        filename = upload.filename or "project-document.pdf"
        if not filename.lower().endswith(".pdf"):
            raise ValueError("only PDF uploads are accepted by this route")
        generic = await add_project_upload(project_ref, request, upload)
        pages = []
        for item in generic.get("blocks", []):
            page_match = re.search(r"#page=(\d+)", str(item.get("ref", "")))
            if page_match:
                pages.append({"page_number": int(page_match.group(1)), "status": item["status"],
                              "source_id": item["source_id"], "content_sha256": item["sha256"]})
        return {**generic, "pdf_sha256": generic.get("file_sha256"), "total_pages": len(pages),
                "pages": pages, "ocr_required_pages": [x["page_number"] for x in pages if x["status"] == "OCR_REQUIRED"]}

    @r.post("/projects/{project_ref}/sources/upload")
    async def add_project_upload(project_ref: str, request: Request, upload: UploadFile = UploadFileField(...)):
        import hashlib, re, uuid
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref):
            raise ValueError("project_ref must contain only letters, numbers, dot, underscore, colon or hyphen")
        from probatum.context.ingestion import MAX_UPLOAD_BYTES
        filename = upload.filename or "project-document.txt"
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        content_type = upload.content_type
        await upload.close()
        from probatum.context.ingestion import ingest_document, IngestionError
        try:
            result = await parse_off_loop(ingest_document, data, filename, content_type)
        except IngestionError as exc:
            raise ValueError(str(exc)) from None
        uid = owner_id(request)
        pages = []
        for block in result["blocks"]:
            text = str(block.get("text", ""))
            status = str(block.get("status", "EXTRACTION_FAILED"))
            if status == "QUARANTINED":
                text = f"Quarantined upload; source content was not extracted. File SHA-256: {result['file_sha256']}"
            digest = hashlib.sha256(text.encode()).hexdigest()
            from probatum.context.manager import INJECTION
            flags = ["possible_injection"] if text and INJECTION.search(text) else []
            if result["scan"].get("status") == "NOT_CONFIGURED":
                flags.append("malware_scan_not_configured")
            item = store.add_project_source("ps_" + uuid.uuid4().hex[:20], uid, project_ref,
                ("project_pdf_page" if result["format"] == "pdf" else "project_file"),
                f"{result['filename']}#{block.get('ref', 'block=1')}", digest,
                text, "user_provided", status, flags,
                {**(block.get("metadata") or {}), "origin": "USER_UPLOADED_DOCUMENT",
                 "source_format": result["format"], "original_file_sha256": result["file_sha256"],
                 "malware_scan": result["scan"], "source_block_kind": block.get("kind")})
            pages.append({"source_id": item["id"], "ref": item["ref"], "status": status,
                          "sha256": item["sha256"], "chars": len(text)})
        return {"project_ref": project_ref, "filename": result["filename"],
                "format": result["format"], "file_sha256": result["file_sha256"],
                "malware_scan": result["scan"], "quarantined": result.get("quarantined", False),
                "quarantine_reasons": result.get("quarantine_reasons", []), "blocks": pages}

    @r.delete("/projects/{project_ref}/sources/{source_id}")
    def remove_project_source(project_ref: str, source_id: str, request: Request,
                              body: SourceRevocation | None = None):
        # A project source can already have been imported into several tasks.
        # Revoke it through the lineage-aware path so saved copies and embeddings
        # are redacted as well; do not physically erase the provenance tombstone.
        item = store.project_source(source_id, owner_id(request))
        if item["project_ref"] != project_ref:
            raise KeyError(source_id)
        result = store.revoke_project_source(
            source_id, owner_id(request),
            (body.reason if body else "Project source owner requested deletion and propagation of saved copies."),
        )
        return {"deleted": True, **result}

    @r.post("/tasks/{task_id}/context/retrieve")
    def retrieve_context_sources(task_id: str, body: ContextRetrieve, request: Request):
        require_task_role(request, task_id, "MEMBER")
        result = source_retriever(request).search(task_id, body.query, body.limit,
                    include_task_sources=body.include_task_sources, project_ref=body.project_ref,
                    task_refs=body.task_refs)
        imported = ctx.import_retrieved(task_id, result["items"], result.get("query_sha256", ""))
        public_items = [{k: value for k, value in item.items() if k != "text"}
                        for item in result["items"]]
        return {**{k: v for k, v in result.items() if k != "items"},
                "items": public_items, "import": imported}

    def draft(task_id, answer=None):
        try:
            return intake.draft(task_id, answer)
        except ModelError as e:  # the task is saved; POST .../retry resumes it
            return JSONResponse({"task_id": task_id, "retry": True,
                "error": "The AI service is not responding. Your task is saved; please try again in a minute."}, 503)

    @r.post("/tasks")
    def new(body: Text, request: Request):
        return draft(intake.receive(body.text, owner_id(request)))

    def public_job(job_record: dict | None):
        if not job_record:
            return None
        return {k: job_record.get(k) for k in ("id", "task_id", "status", "attempts", "error", "created_at", "updated_at", "run_after", "cancel_requested", "pause_requested", "dead_lettered_at", "started_at") }

    @r.get("/tasks")
    def list_tasks(request: Request, limit: int = 100):
        return {"items": store.list_tasks_for_user(owner_id(request), limit)}

    @r.post("/tasks/{task_id}/sharing")
    def set_task_sharing(task_id: str, body: TaskSharing, request: Request):
        return store.set_task_visibility(task_id, owner_id(request), body.visibility)

    @r.get("/tasks/{task_id}")
    def get(task_id: str, request: Request):
        rec = store.get(task_id, owner_id(request))
        arts = [{**a, "content": json.loads(a["content"])} for a in store.artifacts(task_id)]
        active_job = store.active_job_for_task(task_id)
        from probatum.orchestration.plan import execution_waves
        plan = rec.get("plan")
        waves = execution_waves(plan) if plan and plan.get("nodes") else []
        is_task_owner = rec.get("owner_id") == owner_id(request)
        model_usage = store.task_usage_summary(str(rec.get("tenant_id") or f"tenant:{rec.get('owner_id', 'local-user')}"),
                                                str(rec.get("owner_id", "local-user")), task_id)
        return {**rec, "execution_waves": waves, "sources": store.sources(task_id), "artifacts": arts,
                "model_usage": model_usage,
                "active": bool(active_job) or task_id in running,
                "active_job": public_job(active_job),
                "execution_control": (store.task_control(task_id, owner_id(request))
                                      if rec.get("owner_id") == owner_id(request) else
                                      {"task_id": task_id, "pause_requested": False, "role": store.task_role(rec.get("tenant_id"), owner_id(request))}),
                "source_revocation_alerts": store.source_revocations_for_task(task_id),
                "reviews": store.review_requests(owner_id(request), task_id),
                "tool_grants": ([grant.model_dump(mode="json") for grant in store.tool_grants(task_id, owner_id(request), include_revoked=True)]
                                if rec.get("owner_id") == owner_id(request) else []),
                # Saved skill manifests may contain private source/context metadata.
                # Shared task readers must not inherit access to separately owned skills.
                "workflow": (next((public_view(k, f"skill:{k['id']}" in running) for k in store.skills(task_id)), None)
                             if is_task_owner else None)}

    @r.get("/tasks/{task_id}/events")
    def task_events(task_id: str, request: Request):
        store.get(task_id, owner_id(request))
        return {"items": store.audit_events(task_id)}

    @r.get("/tasks/{task_id}/assurance")
    def task_assurance(task_id: str, request: Request):
        store.get(task_id, owner_id(request))
        artifacts = store.artifacts(task_id)
        artifact = next((a for a in reversed(artifacts) if a["node_id"] == "assurance_record"), None)
        if not artifact:
            return {"available": False, "state": store.get(task_id, owner_id(request))["state"]}
        return {"available": True, "record": json.loads(artifact["content"])}

    @r.post("/tasks/{task_id}/retry")
    def retry(task_id: str, request: Request):
        require_task_role(request, task_id, "MEMBER")
        return draft(task_id)

    @r.post("/tasks/{task_id}/answers")
    def answers(task_id: str, body: Text, request: Request):
        require_task_role(request, task_id, "MEMBER")
        return draft(task_id, body.text)

    @r.post("/tasks/{task_id}/confirm")
    def confirm(task_id: str, body: Confirm, request: Request):
        require_task_role(request, task_id, "MEMBER")
        return intake.confirm(task_id, body.version, owner_id(request))

    @r.post("/tasks/{task_id}/context/files")
    def add_file(task_id: str, body: File, request: Request):
        require_task_role(request, task_id, "MEMBER")
        return ctx.add_file(task_id, body.filename, body.text)

    @r.delete("/tasks/{task_id}/context/sources/{source_id}")
    def revoke_task_source(task_id: str, source_id: int, body: SourceRevocation = SourceRevocation(), request: Request = None):
        """Remove a source and recursively redact owned TASK_HISTORY copies.

        Existing generated artifacts are retained as historical records and the
        affected tasks receive an audit alert requiring reassessment.
        """
        require_task_role(request, task_id, "OWNER")
        return store.revoke_task_source(task_id, source_id, owner_id(request), body.reason)

    @r.post("/tasks/{task_id}/context/upload")
    async def add_document_upload(task_id: str, request: Request, upload: UploadFile = UploadFileField(...)):
        require_task_role(request, task_id, "MEMBER")
        from probatum.context.ingestion import MAX_UPLOAD_BYTES
        filename = upload.filename or "document.txt"
        data = await upload.read(MAX_UPLOAD_BYTES + 1)
        content_type = upload.content_type
        await upload.close()
        return await parse_off_loop(ctx.add_upload, task_id, filename, data, content_type)

    @r.post("/tasks/{task_id}/context/pdf/ocr")
    async def add_ocr_pdf(task_id: str, request: Request, upload: UploadFile = UploadFileField(...)):
        """Explicitly invoke the separate OCR capability for scanned PDF pages."""
        require_task_role(request, task_id, "MEMBER")
        from probatum.context.extractors import MAX_PDF_BYTES
        filename = upload.filename or "document.pdf"
        data = await upload.read(MAX_PDF_BYTES + 1)
        content_type = upload.content_type
        await upload.close()
        if not filename.lower().endswith(".pdf"):
            raise ValueError("OCR is available only for PDF uploads")
        return await parse_off_loop(ctx.add_upload, task_id, filename, data, content_type, perform_ocr=True)

    @r.post("/tasks/{task_id}/context/pdf")
    async def add_pdf(task_id: str, request: Request, upload: UploadFile = UploadFileField(...)):
        require_task_role(request, task_id, "MEMBER")
        filename = upload.filename or "document.pdf"
        if not filename.lower().endswith(".pdf"):
            raise ValueError("only PDF files are accepted by this upload route")
        from probatum.context.extractors import MAX_PDF_BYTES
        data = await upload.read(MAX_PDF_BYTES + 1)
        content_type = upload.content_type
        await upload.close()
        return await parse_off_loop(ctx.add_pdf, task_id, filename, data, content_type)

    def audit_tool_denial(task_id: str, actor_id: str, tool_id: str, reason_code: str, user_input: str) -> None:
        digest = hashlib.sha256(user_input.encode("utf-8", errors="replace")).hexdigest()
        store.append_event(task_id, "TOOL_CALL_DENIED", "SYSTEM", "tool_broker",
            {"tool_id": tool_id, "actor_id": actor_id, "reason_code": reason_code,
             "request_sha256": digest})

    @r.get("/tasks/{task_id}/tool-grants")
    def list_tool_grants(task_id: str, request: Request):
        uid = owner_id(request)
        access = require_task_role(request, task_id, "VIEWER")
        if access["owner_id"] != uid:
            raise PermissionError("tool grants are visible only to the task owner")
        return {"task_id": task_id, "items": [grant.model_dump(mode="json")
                for grant in store.tool_grants(task_id, uid, include_revoked=True)]}

    @r.post("/tasks/{task_id}/tool-grants", status_code=201)
    def create_tool_grant(task_id: str, body: ToolGrantCreate, request: Request):
        uid = owner_id(request)
        access = require_task_role(request, task_id, "OWNER")
        task = store.get_task(task_id, uid)
        if access["owner_id"] != uid:
            raise PermissionError("only the task owner can grant a tool permission")
        registered = ctx.tool_broker.registry.get(body.tool_id)
        manifest = registered.manifest
        if manifest.access_class != "READ":
            raise PermissionError("write-capable tools cannot be granted through this read-only consent endpoint")
        required = set(manifest.required_scopes)
        supplied = set(body.scopes)
        if len(body.scopes) != len(supplied):
            raise ValueError("duplicate tool scopes are not permitted")
        if supplied != required:
            raise ValueError("the grant must contain exactly the tool's declared scopes")
        if store.authorized_tool_grant(task_id, uid, task.tenant_id, manifest.tool_id,
                                       manifest.version, list(manifest.required_scopes)) is not None:
            raise Conflict("an active grant already exists for this task, tool version and exact scopes")
        created = datetime.now(timezone.utc)
        record = ToolGrant(grant_id="tg_" + uuid.uuid4().hex[:24], task_id=task_id,
            tenant_id=task.tenant_id, owner_id=uid, tool_id=manifest.tool_id,
            tool_version=manifest.version, scopes=sorted(supplied), status="GRANTED", granted_by=uid,
            created_at=created.isoformat(), expires_at=(created + timedelta(seconds=body.expires_in_seconds)).isoformat(),
            reason=body.reason)
        store.add_tool_grant(record)
        return record.model_dump(mode="json")

    @r.delete("/tasks/{task_id}/tool-grants/{grant_id}")
    def revoke_tool_grant(task_id: str, grant_id: str, request: Request, body: ToolGrantRevoke = ToolGrantRevoke()):
        require_task_role(request, task_id, "OWNER")
        return store.revoke_tool_grant(grant_id, task_id, owner_id(request), body.reason).model_dump(mode="json")

    @r.post("/tasks/{task_id}/context/search")
    def run_search(task_id: str, body: Text, request: Request):
        uid = owner_id(request)
        require_task_role(request, task_id, "OWNER")
        task = store.get_task(task_id, uid)
        grant = store.authorized_tool_grant(task_id, uid, task.tenant_id, "web_search", "1.1", ["web_search:read"])
        if grant is None:
            audit_tool_denial(task_id, uid, "web_search", "MISSING_OR_EXPIRED_USER_GRANT", body.text)
            raise PermissionError("authorize web search for this task before using it")
        from probatum.tools.broker import ToolPrincipal
        principal = ToolPrincipal(actor_id=uid, tenant_id=task.tenant_id,
            granted_scopes=frozenset(grant.scopes), task_permissions=frozenset(grant.scopes))
        try:
            return ctx.run_search(task_id, body.text, principal, request.headers.get("Idempotency-Key"))
        except SearchError as e:
            return JSONResponse({"task_id": task_id, "error": str(e), "retry": True}, 503)

    @r.post("/tasks/{task_id}/context/research")
    def agent_research(task_id: str, request: Request):
        uid = owner_id(request)
        require_task_role(request, task_id, "OWNER")
        task = store.get_task(task_id, uid)
        grant = store.authorized_tool_grant(task_id, uid, task.tenant_id, "web_search", "1.1", ["web_search:read"])
        if grant is None:
            audit_tool_denial(task_id, uid, "web_search", "MISSING_OR_EXPIRED_USER_GRANT", "research agent")
            raise PermissionError("authorize web search for this task before using it")
        from probatum.tools.broker import ToolPrincipal
        principal = ToolPrincipal(actor_id=uid, tenant_id=task.tenant_id,
            granted_scopes=frozenset(grant.scopes), task_permissions=frozenset(grant.scopes))
        try:
            return research(ctx, api_model, task_id, principal)
        except ModelError:
            return JSONResponse({"task_id": task_id, "retry": True,
                "error": "The AI service is not responding. Please try again in a minute."}, 503)

    @r.post("/tasks/{task_id}/context/fetch")
    def fetch_public_page(task_id: str, body: Text, request: Request):
        uid = owner_id(request)
        require_task_role(request, task_id, "OWNER")
        task = store.get_task(task_id, uid)
        grant = store.authorized_tool_grant(task_id, uid, task.tenant_id, "web_fetch", "1.0", ["web_fetch:read"])
        if grant is None:
            audit_tool_denial(task_id, uid, "web_fetch", "MISSING_OR_EXPIRED_USER_GRANT", body.text)
            raise PermissionError("authorize public page retrieval for this task before using it")
        from probatum.tools.broker import ToolPrincipal
        principal = ToolPrincipal(actor_id=uid, tenant_id=task.tenant_id,
            granted_scopes=frozenset(grant.scopes), task_permissions=frozenset(grant.scopes))
        from probatum.tools.fetch import FetchError
        try:
            return ctx.run_fetch(task_id, body.text, principal, request.headers.get("Idempotency-Key"))
        except FetchError as exc:
            return JSONResponse({"task_id": task_id, "error": str(exc), "retry": False}, 422)

    @r.get("/tasks/{task_id}/tool-actions")
    def list_tool_actions(task_id: str, request: Request):
        access = require_task_role(request, task_id, "OWNER")
        if access["owner_id"] != owner_id(request):
            raise PermissionError("tool action details are visible only to the task owner")
        return {"task_id": task_id, "items": [item.model_dump(mode="json") for item in store.tool_actions(task_id)]}

    @r.post("/tasks/{task_id}/context/finalize")
    def finalize(task_id: str, body: Finalize = Finalize(), request: Request = None):
        require_task_role(request, task_id, "MEMBER")
        memory_manager = memory_service(request)
        if body.without_sources:
            ctx._open(task_id)  # no source was added, so collection may not have started
        return ctx.finalize(task_id, tuple(body.missing), include_memory=body.include_memory, memory_manager=memory_manager,
                            memory_scopes=tuple(body.memory_scopes), memory_scope_refs=body.memory_scope_refs,
                            without_sources=body.without_sources)

    def run_inline_job(job_id: str, task_id: str | None = None):
        """Run a durable job synchronously for tests/local development only.

        Production never calls this helper: API and worker are separate processes,
        and queued work survives API restarts.
        """
        try:
            return worker.run_once(job_id, force_due=True)
        finally:
            if task_id:
                running.discard(task_id)

    @r.get("/jobs/{job_id}")
    def get_job(job_id: str, request: Request):
        job = store.job(job_id)
        store.get(job["task_id"], owner_id(request))
        return public_job(job)

    @r.get("/jobs/{job_id}/events")
    def get_job_events(job_id: str, request: Request):
        return {"items": store.job_events(job_id, owner_id(request))}

    @r.post("/jobs/{job_id}/cancel", status_code=202)
    def cancel_job(job_id: str, request: Request):
        return public_job(store.request_job_control(job_id, owner_id(request), "cancel"))

    @r.post("/jobs/{job_id}/pause", status_code=202)
    def pause_job(job_id: str, request: Request):
        return public_job(store.request_job_control(job_id, owner_id(request), "pause"))

    @r.post("/jobs/{job_id}/resume", status_code=202)
    def resume_job(job_id: str, request: Request):
        return public_job(store.request_job_control(job_id, owner_id(request), "resume"))

    @r.get("/usage")
    def get_usage(request: Request):
        uid = owner_id(request)
        tenant_id = f"tenant:{uid}"
        return {"owner": store.usage_snapshot(tenant_id, uid),
                "tenant": store.usage_snapshot(tenant_id, "__tenant__")}

    @r.get("/usage/attribution")
    def get_usage_attribution(request: Request):
        uid = owner_id(request)
        return {"items": store.usage_attribution(f"tenant:{uid}", uid, limit=2000)}

    @r.put("/usage/limits")
    def update_usage_limit(body: UsageLimitUpdate, request: Request):
        uid = owner_id(request)
        return store.set_usage_limit(f"tenant:{uid}", uid, body.resource, body.limit, body.window_seconds)

    @r.post("/data/exports", status_code=202)
    def create_data_export(request: Request):
        try:
            return store.create_data_export(owner_id(request))
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @r.get("/data/exports/{export_id}")
    def get_data_export(export_id: str, request: Request):
        return store.data_export_for_owner(export_id, owner_id(request))

    @r.delete("/account/data")
    def delete_account_data(body: DeleteAccountData, request: Request):
        uid = owner_id(request)
        user = store.user_by_id(uid)
        if not user:
            raise HTTPException(409, "legacy demo accounts cannot use account-data deletion")
        try:
            auth.verify_current_password(uid, body.current_password)
            if str(user.get("email", "")).casefold() != body.email.strip().casefold():
                raise PermissionError("account email confirmation does not match")
            return store.delete_user_data(uid, confirmation_email=body.email)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc

    @r.get("/objects/{object_id}")
    def download_object(object_id: str, request: Request):
        record, data = store.read_object(object_id, owner_id(request))
        filename = f"{object_id}-{record['sha256'][:12]}"
        return Response(content=data, media_type=record["content_type"],
                        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                                 "X-Content-SHA256": record["sha256"],
                                 "Cache-Control": "private, no-store"})

    @r.post("/tasks/{task_id}/run", status_code=202)
    def run(task_id: str, opts: RunOpts = RunOpts(), request: Request = None):
        require_task_role(request, task_id, "MEMBER")
        task_record = store.get(task_id, owner_id(request))
        state = task_record["state"]
        if state not in ("CONTEXT_READY", "COMPILED", "PLANNED", "PLAN_VALIDATED", "RUNNING", "PAUSED_RETRYABLE", "WAITING_FOR_APPROVAL", "WAITING_FOR_REVIEW", "ASSEMBLED", "ASSURING", "REPAIR_PENDING"):
            raise IllegalTransition(f"cannot run in {state}")
        payload = {"kind": "TASK_RUN", "demo_fault": opts.demo_fault}
        job_key = f"task:{task_id}:version:{task_record['version']}:run:{opts.demo_fault or 'none'}"
        queued = store.enqueue_job(task_id, job_key, payload=payload)
        # A failed infrastructure job can be explicitly re-enqueued while the
        # task remains resumable. Completed tasks cannot reach this endpoint.
        base_key, retry = job_key, 1
        # A cancelled job is finished too: running again needs a new one.
        while queued["status"] in ("FAILED", "CANCELLED"):
            retry += 1
            job_key = f"{base_key}:retry:{retry}"
            queued = store.enqueue_job(task_id, job_key, payload=payload)
        if inline_jobs and queued["status"] in ("QUEUED", "RETRY_WAIT"):
            with start_lock:
                start = task_id not in running
                if start:
                    running.add(task_id)
            if start:
                # Local/test mode uses the same persisted lease path but runs
                # synchronously. Production always leaves the job for a worker.
                run_inline_job(queued["id"], task_id)
                queued = store.job(queued["id"])
        return {"task_id": task_id, "job_id": queued["id"], "job_status": queued["status"],
                "started": bool(queued.get("attempts", 0)) or queued["status"] in ("QUEUED", "RETRY_WAIT"),
                "execution_mode": "inline_development" if inline_jobs else "durable_worker"}

    @r.post("/tasks/{task_id}/pause", status_code=202)
    def pause_task(task_id: str, body: TaskPause, request: Request):
        """Request a pause at the next safe DAG boundary; the active wave is allowed to commit."""
        require_task_role(request, task_id, "OWNER")
        control = store.request_task_pause(task_id, owner_id(request), body.reason, body.title, body.instructions)
        phase = "ASSURANCE" if store.get(task_id, owner_id(request))["state"] in {"ASSEMBLED", "ASSURING", "REPAIR_PENDING"} else "EXECUTION"
        return {**control, "accepted": True, "phase": phase,
                "message": ("Pause requested. Probatum will stop after the current assurance check is persisted."
                            if phase == "ASSURANCE" else
                            "Pause requested. Probatum will stop after the active execution wave commits.")}

    @r.get("/tasks/{task_id}/control")
    def task_control(task_id: str, request: Request):
        store.get(task_id, owner_id(request))
        return store.task_control(task_id, owner_id(request))

    @r.get("/reviews")
    def list_reviews(request: Request, status: str | None = None):
        allowed = {None, "PENDING", "APPROVED", "REJECTED"}
        if status not in allowed:
            raise ValueError("unsupported review status")
        return {"items": review_service(request).list(status=status)}

    @r.get("/tasks/{task_id}/reviews")
    def task_reviews(task_id: str, request: Request, status: str | None = None):
        store.get(task_id, owner_id(request))
        if status not in {None, "PENDING", "APPROVED", "REJECTED"}:
            raise ValueError("unsupported review status")
        return {"items": review_service(request).list(task_id=task_id, status=status)}

    @r.post("/tasks/{task_id}/reviews", status_code=201)
    def request_deliverable_review(task_id: str, body: ReviewCreate, request: Request):
        require_task_role(request, task_id, "OWNER")
        review = review_service(request).request_deliverable_review(task_id, body.title, body.instructions)
        return review

    @r.post("/reviews/{review_id}/decision")
    def decide_review(review_id: str, body: ReviewDecision, request: Request):
        svc = review_service(request)
        current = svc.get(review_id)
        decided = svc.decide(review_id, body.expected_version, body.decision, body.comment)
        resume = None
        if current["review_type"] in {"PLAN_APPROVAL", "EXECUTION_INTERVENTION", "ASSURANCE_INTERVENTION"} and body.decision == "APPROVE":
            task = store.get(current["task_id"], owner_id(request))
            expected_state = "WAITING_FOR_APPROVAL" if current["review_type"] == "PLAN_APPROVAL" else "WAITING_FOR_REVIEW"
            if task["state"] == expected_state:
                key = f"review-resume:{review_id}:v{decided['version']}"
                queued = store.enqueue_job(current["task_id"], key, payload={"kind": "TASK_RUN"})
                if inline_jobs and queued["status"] in ("QUEUED", "RETRY_WAIT"):
                    with start_lock:
                        start = current["task_id"] not in running
                        if start:
                            running.add(current["task_id"])
                    if start:
                        run_inline_job(queued["id"], current["task_id"])
                        queued = store.job(queued["id"])
                resume = {"job_id": queued["id"], "job_status": queued["status"],
                          "execution_mode": "inline_development" if inline_jobs else "durable_worker"}
            else:
                # Idempotent replay after the worker has already resumed/completed:
                # do not enqueue a second execution for the same approval.
                active = store.active_job_for_task(current["task_id"])
                resume = {"job_id": active["id"] if active else None,
                          "job_status": active["status"] if active else "NOT_NEEDED",
                          "task_state": task["state"], "already_resumed": True}
        return {"review": decided, "resume": resume}

    @r.post("/tasks/{task_id}/skill")
    def make_skill(task_id: str, body: Name = Name(), request: Request = None):
        require_task_role(request, task_id, "OWNER")
        if store.skills(task_id):
            raise IllegalTransition("a workflow was already saved from this task")
        rec = store.get(task_id)
        arts = {a["node_id"]: json.loads(a["content"]) for a in store.artifacts(task_id)}
        if "assurance_record" not in arts:
            raise NotReady("only a finished task that delivered a report can become a workflow")
        m = build_manifest(rec, arts["assurance_record"], store.sources(task_id, with_text=True), body.name, owner_id(request))
        store.add_skill(m["skill_id"], task_id, m["name"], m)
        return public_view(store.get_skill(m["skill_id"]), False)

    @r.get("/skills")
    def list_skills(request: Request):
        items = [public_view(k, False) for k in store.skills_for_owner(owner_id(request))]
        return {"items": items}

    @r.get("/skills/{skill_id}")
    def get_skill(skill_id: str, request: Request):
        return public_view(store.get_skill(skill_id, owner_id(request)), f"skill:{skill_id}" in running)

    @r.post("/skills/{skill_id}/negatives")
    def add_negative(skill_id: str, body: Text, request: Request):
        with skill_lock:
            k = store.get_skill(skill_id, owner_id(request))
            k["manifest"]["trigger_definition"]["negative_examples"].append(body.text)
            store.save_skill(skill_id, k["status"], k["manifest"])
        return public_view(store.get_skill(skill_id, owner_id(request)), False)

    @r.post("/skills/{skill_id}/tests", status_code=202)
    def test_skill(skill_id: str, request: Request):
        skill_owner = owner_id(request)
        with skill_lock:
            k = store.get_skill(skill_id, skill_owner)
            if k["status"] == "APPROVED":
                raise IllegalTransition("an approved workflow cannot be retested")
            if k["status"] == "TESTING":
                # Idempotently return the durable active test job for this version.
                manifest = k["manifest"]
                canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(canonical.encode()).hexdigest()
                key = f"skill-test:{skill_id}:v{int(manifest.get('version', 1))}:{digest}"
                queued = store.enqueue_job(k["task_id"], key, payload={
                    "kind": "SKILL_TEST", "skill_id": skill_id, "owner_id": skill_owner,
                    "skill_version": int(manifest.get("version", 1)), "manifest_sha256": digest,
                })
                return {"started": queued["status"] in ("QUEUED", "RUNNING", "RETRY_WAIT"),
                        "job_id": queued["id"], "job_status": queued["status"],
                        "execution_mode": "durable_worker"}
            previous_status = k["status"]
            manifest = k["manifest"]
            canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(canonical.encode()).hexdigest()
            version = int(manifest.get("version", 1))
            key = f"skill-test:{skill_id}:v{version}:{digest}"
            store.save_skill(skill_id, "TESTING", manifest)
            try:
                queued = store.enqueue_job(k["task_id"], key, payload={
                    "kind": "SKILL_TEST", "skill_id": skill_id, "owner_id": skill_owner,
                    "skill_version": version, "manifest_sha256": digest,
                })
            except Exception:
                store.save_skill(skill_id, previous_status, manifest)
                raise
        if inline_jobs and queued["status"] in ("QUEUED", "RETRY_WAIT"):
            run_inline_job(queued["id"])
            queued = store.job(queued["id"])
        return {"started": queued["status"] in ("QUEUED", "RUNNING", "RETRY_WAIT", "SUCCEEDED"),
                "job_id": queued["id"], "job_status": queued["status"],
                "execution_mode": "inline_development" if inline_jobs else "durable_worker"}

    @r.post("/skills/{skill_id}/approve")
    def approve(skill_id: str, request: Request):
        with skill_lock:
            k = store.get_skill(skill_id, owner_id(request))
            v = validate_manifest(k["manifest"])
            if k["status"] != "REVIEW_REQUIRED" or v["result"] != "PASS":
                raise IllegalTransition("approval needs passing tests and every quality check to pass")
            k["manifest"]["approval_status"] = "APPROVED"
            store.save_skill(skill_id, "APPROVED", k["manifest"])
            return public_view(store.get_skill(skill_id, owner_id(request)), False)

    @r.get("/skills/{skill_id}/versions")
    def skill_versions(skill_id: str, request: Request):
        return {"items": store.skill_versions(skill_id, owner_id(request))}

    @r.post("/skills/{skill_id}/versions")
    def create_skill_version(skill_id: str, request: Request):
        with skill_lock:
            return public_view(store.create_skill_version(skill_id, owner_id(request)), False)

    @r.post("/skills/{skill_id}/lifecycle/{action}")
    def skill_lifecycle(skill_id: str, action: str, request: Request):
        if action not in ("deprecate", "revoke"):
            raise IllegalTransition("lifecycle action must be deprecate or revoke")
        with skill_lock:
            status = "DEPRECATED" if action == "deprecate" else "REVOKED"
            return public_view(store.transition_skill_lifecycle(skill_id, owner_id(request), status), False)

    @r.post("/skills/{skill_id}/invoke")
    def invoke(skill_id: str, body: Text, request: Request):
        k = store.get_skill(skill_id, owner_id(request))
        if k["status"] != "APPROVED":
            raise IllegalTransition("only an approved workflow can be run")
        tid = intake.receive(body.text, owner_id(request))
        pinned = store.get_skill_version(skill_id, int(k["manifest"]["version"]), owner_id(request))
        if pinned["status"] != "APPROVED" or pinned["manifest"].get("approval_status") != "APPROVED":
            raise IllegalTransition("the pinned skill version is not approved")
        snapshot = {"id": k["id"], "name": k["name"], "version": int(k["manifest"]["version"]),
                    "manifest": pinned["manifest"]}
        store.save(tid, 1, "GATEWAY_RECORDED", {"skill": snapshot}, "started from approved workflow")
        return draft(tid)

    @app.get("/")
    def index():
        # The document shell uses same-origin SVG/PNG brand assets. Without an
        # explicit img-src, `default-src 'none'` blocks the logo even though the
        # static files are present and served correctly.
        return FileResponse(web / "index.html", headers={"Content-Security-Policy":
                            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
                            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                            "form-action 'self'"})

    app.mount("/static", StaticFiles(directory=web), name="static")
    @r.get("/internal/metrics", include_in_schema=False, dependencies=[Depends(require_platform_admin)])
    def internal_metrics():
        # This route inherits the authenticated router dependency.
        return Response(metrics.render_prometheus(), media_type="text/plain; version=0.0.4; charset=utf-8")

    app.include_router(r)
    app.add_middleware(BodyLimit)  # added last, so it runs before anything reads the body
    return app
