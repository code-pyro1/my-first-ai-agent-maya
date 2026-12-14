"""Administrator identity, diagnostics and enquiry inbox endpoints."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from .. import clock
from ..auth import (
    ADMIN_COOKIE,
    ADMIN_IDLE,
    AdminContext,
    check_csrf,
    clear_session_cookie,
    create_admin_session,
    get_conn,
    get_settings,
    require_admin,
    require_json_content_type,
    set_session_cookie,
    verify_password,
)
from ..bootstrap import ollama_status, storage_status
from ..config import Settings
from ..database import map_storage_error, transaction
from ..errors import ApiError, AUTH_REQUIRED, FILE_TOO_LARGE
from ..services import enquiries, knowledge

router = APIRouter(prefix="/api/admin", tags=["admin"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


def _session_payload(request: Request, admin: AdminContext) -> dict:
    return {
        "request_id": request.state.request_id,
        "username": admin.username,
        "csrf_token": admin.csrf_token,
        "expires_at": admin.expires_at,
        "absolute_expires_at": admin.absolute_expires_at,
    }


@router.get("/session")
def read_session(request: Request, admin: AdminContext = Depends(require_admin)) -> dict:
    return _session_payload(request, admin)


@router.post("/login")
def login(
    request: Request,
    response: Response,
    payload: LoginRequest,
    _content_type: None = Depends(require_json_content_type),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    throttle = request.app.state.login_throttle
    client = request.client.host if request.client else "local"
    retry_after = throttle.retry_after(payload.username, client)
    if retry_after > 0:
        raise ApiError(
            429,
            "RATE_LIMITED",
            f"Too many failed sign-in attempts. Try again in {retry_after} seconds.",
            retryable=True,
            headers={"Retry-After": str(retry_after)},
        )

    admin_row = conn.execute(
        "SELECT * FROM administrators WHERE username = ? COLLATE NOCASE",
        (payload.username.strip(),),
    ).fetchone()
    valid = admin_row is not None and verify_password(payload.password, admin_row["password_hash"])
    if not valid:
        throttle.record_failure(payload.username, client)
        raise ApiError(401, AUTH_REQUIRED, "Sign-in failed. Check your details and try again.")

    throttle.clear(payload.username, client)
    token, csrf, absolute = create_admin_session(conn, settings, admin_row)
    set_session_cookie(response, ADMIN_COOKIE, token, max_age=8 * 60 * 60)
    return {
        "request_id": request.state.request_id,
        "username": admin_row["username"],
        "csrf_token": csrf,
        "expires_at": clock.to_iso(clock.now() + ADMIN_IDLE),
        "absolute_expires_at": absolute,
    }


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    response: Response,
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    check_csrf(request, admin.csrf_token)
    with transaction(conn):
        conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (admin.token_hash,))
    clear_session_cookie(response, ADMIN_COOKIE)
    response.status_code = 204
    return response


@router.get("/health")
def health(
    request: Request,
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    state = conn.execute("SELECT knowledge_revision FROM app_state WHERE id = 1").fetchone()
    started = request.app.state.started_at
    uptime = max(0, int((clock.now() - started).total_seconds()))
    counts = knowledge.corpus_counts(conn)
    thread = getattr(request.app.state, "ingestion_thread", None)
    worker_running = bool(thread is not None and thread.is_alive())
    return {
        "request_id": request.state.request_id,
        "app": {"mode": settings.mode, "uptime_seconds": uptime},
        "storage": storage_status(settings),
        "models": ollama_status(settings),
        "ingestion": {
            "status": "running" if worker_running else "stopped",
            "worker_running": worker_running,
            "queued_versions": counts["queued_versions"],
            "detail": (
                "Background document processing is running."
                if worker_running
                else "The processing worker is not running; queued documents will wait."
            ),
        },
        "knowledge": {
            "revision": int(state["knowledge_revision"]) if state else 0,
            "documents": counts["documents"],
            "published_documents": counts["published"],
            "retained_chars": counts["retained_chars"],
            "retained_chunks": counts["retained_chunks"],
        },
    }


# ------------------------------------------------------------------- enquiries
@router.get("/enquiries")
def list_enquiries(
    request: Request,
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    result = enquiries.list_enquiries(conn, status=status, page=page, page_size=page_size)
    return {"request_id": request.state.request_id, **result}


@router.get("/enquiries/{enquiry_id}")
def read_enquiry(
    request: Request,
    enquiry_id: str,
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    row = enquiries.get_enquiry(conn, enquiry_id)
    return {"request_id": request.state.request_id, "enquiry": enquiries.row_to_detail(row)}


@router.patch("/enquiries/{enquiry_id}")
def update_enquiry(
    request: Request,
    enquiry_id: str,
    payload: enquiries.EnquiryStatusChange,
    _content_type: None = Depends(require_json_content_type),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        row = enquiries.change_status(
            conn,
            enquiry_id,
            new_status=payload.status,
            expected_row_version=payload.expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "enquiry": enquiries.row_to_detail(row)}


@router.delete("/enquiries/{enquiry_id}", status_code=204)
def remove_enquiry(
    request: Request,
    enquiry_id: str,
    expected_row_version: int = Query(ge=1),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> Response:
    check_csrf(request, admin.csrf_token)
    try:
        enquiries.delete_enquiry(conn, enquiry_id, expected_row_version=expected_row_version)
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    response = Response(status_code=204)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


# ------------------------------------------------------------------ documents
class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: str = Field(min_length=1, max_length=100)
    expected_row_version: int = Field(ge=1)
    acknowledged_publication: bool


class RowVersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_row_version: int = Field(ge=1)


def _extension_for(filename: str) -> str:
    name = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""


async def _read_upload(upload: UploadFile) -> tuple[str, str, bytes]:
    data = await upload.read(knowledge.MAX_FILE_BYTES + 1)
    return upload.filename or "", _extension_for(upload.filename or ""), data


@router.get("/documents")
def list_documents(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    result = knowledge.list_documents(conn, page=page, page_size=page_size)
    return {"request_id": request.state.request_id, **result}


@router.post("/documents", status_code=202)
async def create_document(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(...),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    filename, extension, data = await _read_upload(file)
    try:
        result = knowledge.create_document(
            conn, settings, title=title, filename=filename, extension=extension, data=data
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, **result}


@router.get("/documents/{document_id}")
def read_document(
    request: Request,
    document_id: str,
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    result = knowledge.document_detail(conn, document_id)
    return {"request_id": request.state.request_id, "document": result}


@router.get("/versions/{version_id}/preview")
def preview_version(
    request: Request,
    version_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    result = knowledge.preview_version(conn, version_id, page=page, page_size=page_size)
    return {"request_id": request.state.request_id, **result}


@router.post("/documents/{document_id}/versions", status_code=202)
async def create_replacement(
    request: Request,
    document_id: str,
    file: UploadFile = File(...),
    expected_row_version: int = Form(...),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    filename, extension, data = await _read_upload(file)
    try:
        result = knowledge.create_replacement_version(
            conn, settings, document_id=document_id,
            expected_row_version=expected_row_version,
            filename=filename, extension=extension, data=data,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, **result}


@router.post("/versions/{version_id}/retry", status_code=202)
def retry_version(
    request: Request,
    version_id: str,
    payload: RowVersionRequest,
    _content_type: None = Depends(require_json_content_type),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.retry_version(
            conn, version_id=version_id,
            expected_row_version=payload.expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, **result}


@router.delete("/documents/{document_id}/pending")
def discard_pending(
    request: Request,
    document_id: str,
    expected_row_version: int = Query(ge=1),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.discard_pending(
            conn, settings, document_id=document_id,
            expected_row_version=expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "document": result}


@router.post("/documents/{document_id}/publish")
def publish_document(
    request: Request,
    document_id: str,
    payload: PublishRequest,
    _content_type: None = Depends(require_json_content_type),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.publish_version(
            conn, settings, document_id=document_id, version_id=payload.version_id,
            expected_row_version=payload.expected_row_version,
            acknowledged_publication=payload.acknowledged_publication,
            gateway=request.app.state.gateway,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "document": result}


@router.post("/documents/{document_id}/unpublish")
def unpublish_document(
    request: Request,
    document_id: str,
    payload: RowVersionRequest,
    _content_type: None = Depends(require_json_content_type),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.unpublish_document(
            conn, document_id=document_id,
            expected_row_version=payload.expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "document": result}


@router.delete("/documents/{document_id}")
def remove_document(
    request: Request,
    document_id: str,
    expected_row_version: int = Query(ge=1),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.delete_document(
            conn, settings, document_id=document_id,
            expected_row_version=expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "document": result}


@router.post("/documents/{document_id}/cleanup")
def retry_cleanup(
    request: Request,
    document_id: str,
    payload: RowVersionRequest,
    _content_type: None = Depends(require_json_content_type),
    admin: AdminContext = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    check_csrf(request, admin.csrf_token)
    try:
        result = knowledge.retry_cleanup(
            conn, settings, document_id=document_id,
            expected_row_version=payload.expected_row_version,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    return {"request_id": request.state.request_id, "document": result}
