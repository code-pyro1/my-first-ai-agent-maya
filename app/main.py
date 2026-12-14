"""Application factory, request hardening, error envelope and pages.

One FastAPI process serves server-rendered pages and JSON endpoints from the
same origin. There is no CORS surface, no external asset host and no remote
model endpoint.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import clock
from .adapters.local_models import ModelGate, OllamaGateway
from .api import admin as admin_api
from .api import visitor as visitor_api
from .auth import (
    ADMIN_COOKIE,
    AdminContext,
    LoginThrottle,
    clear_session_cookie,
    resolve_admin,
)
from .bootstrap import ollama_status, storage_status
from .config import PROJECT_ROOT, Settings, ensure_data_dir, load_secret
from .database import connect, map_storage_error
from .services.assistant import ConversationRegistry
from .services.ingestion import recover_interrupted, start_worker, stop_worker
from .errors import (
    ApiError,
    INTERNAL_ERROR,
    NOT_FOUND,
    REQUEST_NOT_ALLOWED,
    VALIDATION_ERROR,
)
from .services.enquiries import purge_expired

logger = logging.getLogger("studioguide")

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
    "object-src 'none'"
)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    ensure_data_dir(settings)
    secret = load_secret(settings)  # ConfigError until `bootstrap` has run

    if not settings.database_path.exists():
        raise RuntimeError(
            f"No database at {settings.database_path}. Run: python -m app.cli bootstrap"
        )

    # Startup cleanup runs before any enquiry data is served, and interrupted
    # ingestion jobs become visibly failed/retryable (F00-R04).
    conn = connect(settings)
    try:
        purge_expired(conn)
        recover_interrupted(conn)
    finally:
        conn.close()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        thread, stop_event = start_worker(settings, app.state.gateway)
        app.state.ingestion_thread = thread
        app.state.ingestion_stop = stop_event
        try:
            yield
        finally:
            stop_worker(thread, stop_event)

    app = FastAPI(
        title="StudioGuide",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.secret = secret
    app.state.started_at = clock.now()
    app.state.login_throttle = LoginThrottle()
    app.state.gateway = OllamaGateway(settings)
    app.state.model_gate = ModelGate()
    app.state.conversations = ConversationRegistry()
    app.state.ingestion_thread = None
    app.state.ingestion_stop = None

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.globals["site_name"] = "Example Design Studio"
    templates.env.globals["demo_label"] = "Fictional learning demo"
    templates.env.globals["human_bytes"] = human_bytes
    app.state.templates = templates

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------ middleware
    @app.middleware("http")
    async def hardening(request: Request, call_next):
        request.state.request_id = f"req-{uuid.uuid4().hex}"
        path = request.url.path
        host = request.headers.get("host", "")
        allowed_hosts = {
            f"{settings.host}:{settings.port}",
            f"localhost:{settings.port}",
            f"[::1]:{settings.port}",
        }
        if host not in allowed_hosts:
            return _json_error(
                request, 403, REQUEST_NOT_ALLOWED, "This request was rejected."
            )
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and path.startswith("/api/"):
            origin = request.headers.get("origin")
            if origin is None or origin.rstrip("/") != settings.origin:
                return _json_error(
                    request,
                    403,
                    REQUEST_NOT_ALLOWED,
                    "This request came from an unrecognised page.",
                )
            raw_length = request.headers.get("content-length")
            if raw_length is not None:
                try:
                    declared = int(raw_length)
                except ValueError:
                    declared = 0
                # Document uploads are the one multipart exception: a 12 MiB
                # HTTP cap covers the single 10 MiB file plus form overhead
                # (PRD 12.3). Every other JSON mutation stays at 64 KiB.
                content_type = request.headers.get("content-type", "").lower()
                is_upload = (
                    path.startswith("/api/admin/documents")
                    and "multipart/form-data" in content_type
                )
                limit = 12 * 1024 * 1024 if is_upload else 64 * 1024
                if declared > limit:
                    return _json_error(
                        request,
                        413,
                        "REQUEST_TOO_LARGE",
                        "That request is too large. Uploads are limited to one file of 10 MiB."
                        if is_upload
                        else "That request is too large.",
                    )

        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if path.startswith("/api/") or path.startswith("/admin"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------ error handlers
    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return _json_error(
            request,
            exc.status_code,
            exc.code,
            exc.message,
            retryable=exc.retryable,
            field_errors=exc.field_errors,
            headers=dict(exc.headers),
            details=exc.details,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        field_errors: dict[str, str] = {}
        for error in exc.errors():
            location = [part for part in error["loc"] if part not in ("body", "query", "path")]
            field = ".".join(str(part) for part in location) or "request"
            message = str(error["msg"]).removeprefix("Value error, ")
            field_errors.setdefault(field, message)
        return _json_error(
            request,
            422,
            VALIDATION_ERROR,
            "Check the highlighted fields.",
            field_errors=field_errors,
        )

    @app.exception_handler(sqlite3.OperationalError)
    async def storage_handler(request: Request, exc: sqlite3.OperationalError):
        mapped = map_storage_error(exc)
        logger.warning("storage failure request_id=%s class=%s", request.state.request_id, exc.__class__.__name__)
        return _json_error(
            request,
            mapped.status_code,
            mapped.code,
            mapped.message,
            retryable=mapped.retryable,
            headers=dict(mapped.headers),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException):
        code = NOT_FOUND if exc.status_code == 404 else "HTTP_ERROR"
        return _json_error(request, exc.status_code, code, "That page or resource is not available.")

    @app.exception_handler(Exception)
    async def unexpected_handler(request: Request, exc: Exception):
        logger.error(
            "unhandled error request_id=%s class=%s", request.state.request_id, exc.__class__.__name__
        )
        return _json_error(
            request,
            500,
            INTERNAL_ERROR,
            "Something went wrong. Use the request ID if you report this.",
        )

    # -------------------------------------------------------------- routers
    app.include_router(visitor_api.router)
    app.include_router(admin_api.router)

    # ------------------------------------------------------------ page routes
    @app.get("/healthz")
    def liveness() -> dict:
        return {"status": "ok"}

    @app.get("/")
    def landing(request: Request):
        return templates.TemplateResponse(
            request,
            "landing.html",
            {
                "page": "home",
                "retention_days": settings.enquiry_retention_days,
                "notice": retention_notice(settings),
            },
        )

    @app.get("/enquiry")
    def enquiry_page(request: Request):
        return templates.TemplateResponse(
            request,
            "enquiry.html",
            {
                "page": "enquiry",
                "retention_days": settings.enquiry_retention_days,
                "notice": retention_notice(settings),
            },
        )

    @app.get("/admin/login")
    def login_page(request: Request):
        conn = connect(settings)
        try:
            token = request.cookies.get(ADMIN_COOKIE)
            if token:
                try:
                    resolve_admin(conn, settings, token)
                except ApiError:
                    pass
                else:
                    return RedirectResponse("/admin/enquiries", status_code=303)
        finally:
            conn.close()
        return templates.TemplateResponse(request, "admin_login.html", {"page": "login"})

    @app.get("/admin")
    def admin_root() -> RedirectResponse:
        return RedirectResponse("/admin/enquiries", status_code=303)

    @app.get("/admin/documents")
    def admin_documents(request: Request):
        admin = _page_admin(request, settings)
        if admin is None:
            return RedirectResponse("/admin/login", status_code=303)
        return templates.TemplateResponse(
            request,
            "admin_documents.html",
            {"page": "documents", "admin": admin, "csrf_token": admin.csrf_token},
        )

    @app.get("/admin/enquiries")
    def admin_enquiries(request: Request):
        admin = _page_admin(request, settings)
        if admin is None:
            return RedirectResponse("/admin/login", status_code=303)
        return templates.TemplateResponse(
            request,
            "admin_enquiries.html",
            {"page": "enquiries", "admin": admin, "csrf_token": admin.csrf_token},
        )

    @app.get("/admin/enquiries/{enquiry_id}")
    def admin_enquiry_detail(request: Request, enquiry_id: str):
        admin = _page_admin(request, settings)
        if admin is None:
            return RedirectResponse("/admin/login", status_code=303)
        return templates.TemplateResponse(
            request,
            "admin_enquiry_detail.html",
            {
                "page": "enquiries",
                "admin": admin,
                "csrf_token": admin.csrf_token,
                "enquiry_id": enquiry_id,
            },
        )

    @app.get("/admin/system")
    def admin_system(request: Request):
        admin = _page_admin(request, settings)
        if admin is None:
            return RedirectResponse("/admin/login", status_code=303)
        return templates.TemplateResponse(
            request,
            "admin_system.html",
            {
                "page": "system",
                "admin": admin,
                "csrf_token": admin.csrf_token,
                "storage": storage_status(settings),
                "models": ollama_status(settings),
                "settings": settings,
            },
        )

    @app.get("/admin/logout")
    def admin_logout_page(request: Request):
        # A link target for no-JS fallback; the API performs the real logout.
        response = RedirectResponse("/admin/login", status_code=303)
        clear_session_cookie(response, ADMIN_COOKIE)
        return response

    return app


def _page_admin(request: Request, settings: Settings) -> AdminContext | None:
    token = request.cookies.get(ADMIN_COOKIE)
    if not token:
        return None
    conn = connect(settings)
    try:
        return resolve_admin(conn, settings, token)
    except ApiError:
        return None
    finally:
        conn.close()


def _json_error(
    request: Request,
    status: int,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    field_errors: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    details: dict | None = None,
) -> JSONResponse:
    body: dict = {
        "error": {"code": code, "message": message, "retryable": retryable},
        "request_id": getattr(request.state, "request_id", "unknown"),
    }
    if field_errors:
        body["error"]["field_errors"] = field_errors
    if details:
        body["error"]["details"] = dict(details)
    return JSONResponse(body, status_code=status, headers=headers or {})


def retention_notice(settings: Settings) -> str:
    days = settings.enquiry_retention_days
    return (
        "Your name, email and enquiry will be saved in this demo's admin inbox for review. "
        f"Your enquiry is available to the team for {days} days unless deleted earlier. "
        "Expired enquiries are hidden and removed during the next cleanup; if the app is closed, "
        "cleanup runs when it next starts. No email is sent by this demo. "
        "Company questions can be asked without submitting contact details."
    )


def human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"
