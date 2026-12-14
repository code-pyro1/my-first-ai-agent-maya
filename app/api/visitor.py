"""Visitor-facing JSON endpoints: session capability and enquiry submission."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..auth import (
    VISITOR_COOKIE,
    VisitorContext,
    check_csrf,
    create_visitor_session,
    get_conn,
    get_settings,
    require_json_content_type,
    require_visitor,
    resolve_visitor,
    set_session_cookie,
)
from ..config import Settings
from ..database import map_storage_error
from ..errors import ApiError, not_found
from ..services import assistant, enquiries

router = APIRouter(prefix="/api", tags=["visitor"])

MAX_JSON_BODY_BYTES = 16 * 1024


def _knowledge_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT knowledge_revision FROM app_state WHERE id = 1").fetchone()
    return int(row[0]) if row else 0


def _guard_body_size(request: Request) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        length = int(raw)
    except ValueError:
        raise ApiError(413, "REQUEST_TOO_LARGE", "The request is not readable.")
    if length > MAX_JSON_BODY_BYTES:
        raise ApiError(413, "REQUEST_TOO_LARGE", "That request is too large.")


@router.post("/visitor/session")
def open_visitor_session(
    request: Request,
    response: Response,
    _content_type: None = Depends(require_json_content_type),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Reuse a valid visitor cookie or issue a fresh 24-hour capability."""
    token = request.cookies.get(VISITOR_COOKIE)
    if token:
        try:
            context = resolve_visitor(conn, settings, token)
        except ApiError as exc:
            if exc.status_code != 401:
                raise
        else:
            response.status_code = 200
            return {
                "request_id": request.state.request_id,
                "csrf_token": context.csrf_token,
                "expires_at": context.expires_at,
                "knowledge_revision": _knowledge_revision(conn),
            }

    token, context = create_visitor_session(conn, settings)
    set_session_cookie(response, VISITOR_COOKIE, token, max_age=24 * 60 * 60)
    response.status_code = 201
    return {
        "request_id": request.state.request_id,
        "csrf_token": context.csrf_token,
        "expires_at": context.expires_at,
        "knowledge_revision": _knowledge_revision(conn),
    }


@router.post("/enquiries")
def submit_enquiry(
    request: Request,
    response: Response,
    payload: enquiries.EnquiryCreate,
    _content_type: None = Depends(require_json_content_type),
    visitor: VisitorContext = Depends(require_visitor),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Save one enquiry atomically, keyed by visitor and idempotency key."""
    _guard_body_size(request)
    check_csrf(request, visitor.csrf_token)
    try:
        result = enquiries.create_enquiry(
            conn,
            secret=request.app.state.secret,
            visitor_session_id=visitor.id,
            visitor_expires_at=visitor.expires_at,
            payload=payload,
            retention_days=settings.enquiry_retention_days,
        )
    except sqlite3.Error as exc:
        raise map_storage_error(exc) from exc
    response.status_code = 201 if result.created else 200
    return {
        "request_id": request.state.request_id,
        "reference": result.enquiry_id,
        "saved_at": result.saved_at,
        "status": result.status,
        "retention_days": settings.enquiry_retention_days,
    }


# ----------------------------------------------------------------------- chat
class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    replace_existing: bool = False


class ChatMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=100)
    message_id: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=5000)


@router.post("/chat/conversations")
def create_conversation(
    request: Request,
    response: Response,
    payload: ConversationCreate,
    _content_type: None = Depends(require_json_content_type),
    visitor: VisitorContext = Depends(require_visitor),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    _guard_body_size(request)
    check_csrf(request, visitor.csrf_token)
    registry = request.app.state.conversations
    conv, created = registry.create_or_get(
        visitor.id,
        replace_existing=payload.replace_existing,
        current_revision=_knowledge_revision(conn),
    )
    response.status_code = 201 if created else 200
    return {
        "request_id": request.state.request_id,
        "conversation_id": conv.id,
        "expires_at": registry.expires_at(conv),
        "knowledge_revision": conv.knowledge_revision,
        "created": created,
    }


@router.get("/chat/conversations/{conversation_id}")
def read_conversation(
    request: Request,
    conversation_id: str,
    visitor: VisitorContext = Depends(require_visitor),
    settings: Settings = Depends(get_settings),
) -> dict:
    registry = request.app.state.conversations
    result = assistant.fetch_messages(settings, registry, conversation_id, visitor.id)
    return {"request_id": request.state.request_id, **result}


@router.delete("/chat/conversations/{conversation_id}", status_code=204)
def delete_conversation(
    request: Request,
    conversation_id: str,
    visitor: VisitorContext = Depends(require_visitor),
) -> Response:
    check_csrf(request, visitor.csrf_token)
    registry = request.app.state.conversations
    if not registry.delete_owned(conversation_id, visitor.id):
        raise not_found("That conversation is not available.")
    response = Response(status_code=204)
    response.headers["X-Request-ID"] = request.state.request_id
    return response


@router.post("/chat/messages")
def post_chat_message(
    request: Request,
    payload: ChatMessageCreate,
    _content_type: None = Depends(require_json_content_type),
    visitor: VisitorContext = Depends(require_visitor),
    settings: Settings = Depends(get_settings),
) -> dict:
    _guard_body_size(request)
    check_csrf(request, visitor.csrf_token)
    result = assistant.ask(
        settings=settings,
        gateway=request.app.state.gateway,
        gate=request.app.state.model_gate,
        registry=request.app.state.conversations,
        visitor_id=visitor.id,
        conversation_id=payload.conversation_id,
        client_message_id=payload.message_id,
        question_raw=payload.question,
    )
    return {"request_id": request.state.request_id, **result}


@router.get("/chat/citations/{handle}")
def read_citation(
    request: Request,
    handle: str,
    visitor: VisitorContext = Depends(require_visitor),
    settings: Settings = Depends(get_settings),
) -> dict:
    result = assistant.fetch_citation(
        settings, request.app.state.conversations, handle, visitor.id
    )
    return {"request_id": request.state.request_id, **result}
