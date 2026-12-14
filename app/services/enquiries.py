"""Enquiry submission and inbox behaviour (flows F04 and F05).

The assistant is deliberately absent from this module: saving an enquiry is a
plain database transaction and works with the model stopped.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import timedelta

from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .. import clock
from ..errors import (
    ApiError,
    SUBMISSION_CONFLICT,
    SUBMISSION_UNAVAILABLE,
    RATE_LIMITED,
    not_found,
    stale_record,
    invalid_transition,
    validation_error,
)
from ..database import transaction

NOTICE_VERSION = "demo-notice-v1"
STATUSES = ("new", "in_progress", "handled")
ALLOWED_TRANSITIONS = {
    "new": {"in_progress", "handled"},
    "in_progress": {"handled"},
    "handled": {"in_progress"},
}
RATE_LIMIT_PER_HOUR = 5


# ------------------------------------------------------------------ validation
class EnquiryCreate(BaseModel):
    """The exact F04 field contract. Extra contact fields are refused."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    name: str = Field(min_length=1, max_length=100)
    email: str = Field(min_length=3, max_length=254)
    enquiry: str = Field(min_length=1, max_length=5000)
    acknowledged_notice: bool
    idempotency_key: str

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Enter your name.")
        if len(cleaned) > 100:
            raise ValueError("Name must be 100 characters or fewer.")
        return cleaned

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Enter your email address.")
        if len(cleaned) > 254:
            raise ValueError("Email must be 254 characters or fewer.")
        try:
            # Syntax-only validation: never a DNS or SMTP deliverability check.
            return validate_email(cleaned, check_deliverability=False).normalized
        except EmailNotValidError as exc:
            raise ValueError("Enter a valid email address.") from exc

    @field_validator("enquiry")
    @classmethod
    def _enquiry(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Enter your enquiry.")
        if len(cleaned) > 5000:
            raise ValueError("Enquiry must be 5,000 characters or fewer.")
        return cleaned

    @field_validator("acknowledged_notice")
    @classmethod
    def _acknowledged(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm that these details will be stored for review.")
        return value

    @field_validator("idempotency_key")
    @classmethod
    def _key(cls, value: str) -> str:
        try:
            return str(uuid.UUID(value.strip()))
        except (ValueError, AttributeError) as exc:
            raise ValueError("The submission key is invalid. Reload the page and try again.") from exc


class EnquiryStatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str
    expected_row_version: int = Field(ge=1)

    @field_validator("status")
    @classmethod
    def _status(cls, value: str) -> str:
        if value not in STATUSES:
            raise ValueError("Choose a valid status.")
        return value


# ------------------------------------------------------------------ canonicalise
def _payload_key(secret: bytes) -> bytes:
    return hmac.new(secret, b"enquiry-payload-v1", hashlib.sha256).digest()


def payload_hmac(secret: bytes, name: str, email: str, enquiry: str) -> str:
    canonical = json.dumps(
        {"name": name, "email": email, "enquiry": enquiry},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(_payload_key(secret), canonical, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class SubmissionResult:
    created: bool
    enquiry_id: str
    saved_at: str
    status: str
    expires_at: str


def create_enquiry(
    conn: sqlite3.Connection,
    *,
    secret: bytes,
    visitor_session_id: str,
    visitor_expires_at: str,
    payload: EnquiryCreate,
    retention_days: int,
) -> SubmissionResult:
    digest = payload_hmac(secret, payload.name, payload.email, payload.enquiry)
    now = clock.now()
    now_iso = clock.to_iso(now)
    expiry = clock.to_iso(now + timedelta(days=retention_days))

    with transaction(conn):
        existing = conn.execute(
            """
            SELECT idempotency_key, payload_hmac, enquiry_id, saved_at, state, expires_at
            FROM enquiry_submissions
            WHERE visitor_session_id = ? AND idempotency_key = ?
            """,
            (visitor_session_id, payload.idempotency_key),
        ).fetchone()

        if existing is not None:
            return _resolve_existing(conn, existing, digest, visitor_session_id)

        # Rate limit applies to genuinely new submissions only. Tombstones still
        # count: the submission happened even if its readable data was deleted.
        cutoff = clock.to_iso(now - timedelta(hours=1))
        window = conn.execute(
            """
            SELECT saved_at FROM enquiry_submissions
            WHERE visitor_session_id = ? AND saved_at > ?
            ORDER BY saved_at ASC
            """,
            (visitor_session_id, cutoff),
        ).fetchall()
        if len(window) >= RATE_LIMIT_PER_HOUR:
            oldest = clock.from_iso(window[0]["saved_at"])
            retry_at = oldest + timedelta(hours=1)
            seconds = max(1, int((retry_at - now).total_seconds()))
            raise ApiError(
                429,
                RATE_LIMITED,
                "You have reached the enquiry limit for now. Your text is kept on this page.",
                retryable=True,
                headers={"Retry-After": str(seconds)},
            )

        enquiry_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO enquiries
                (id, name, email, enquiry, status, row_version, created_at, updated_at, expires_at, notice_version)
            VALUES (?, ?, ?, ?, 'new', 1, ?, ?, ?, ?)
            """,
            (enquiry_id, payload.name, payload.email, payload.enquiry, now_iso, now_iso, expiry, NOTICE_VERSION),
        )
        conn.execute(
            """
            INSERT INTO enquiry_submissions
                (visitor_session_id, idempotency_key, payload_hmac, enquiry_id, saved_at, state, expires_at)
            VALUES (?, ?, ?, ?, ?, 'saved', ?)
            """,
            (visitor_session_id, payload.idempotency_key, digest, enquiry_id, now_iso, visitor_expires_at),
        )
        return SubmissionResult(
            created=True,
            enquiry_id=enquiry_id,
            saved_at=now_iso,
            status="new",
            expires_at=expiry,
        )


def _resolve_existing(
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    digest: str,
    visitor_session_id: str,
) -> SubmissionResult:
    key = existing["idempotency_key"]
    if not hmac.compare_digest(existing["payload_hmac"], digest):
        raise ApiError(
            409,
            SUBMISSION_CONFLICT,
            "This submission key was already used for different details. Start a new enquiry.",
        )
    if existing["state"] == "unavailable":
        raise ApiError(
            410,
            SUBMISSION_UNAVAILABLE,
            "That earlier enquiry is no longer saved. You can start a new enquiry.",
        )
    enquiry = conn.execute(
        "SELECT id, status, expires_at FROM enquiries WHERE id = ?",
        (existing["enquiry_id"],),
    ).fetchone()
    if enquiry is None or clock.from_iso(enquiry["expires_at"]) <= clock.now():
        conn.execute(
            "UPDATE enquiry_submissions SET state = 'unavailable' WHERE visitor_session_id = ? AND idempotency_key = ?",
            (visitor_session_id, key),
        )
        raise ApiError(
            410,
            SUBMISSION_UNAVAILABLE,
            "That earlier enquiry is no longer saved. You can start a new enquiry.",
        )
    return SubmissionResult(
        created=False,
        enquiry_id=enquiry["id"],
        saved_at=existing["saved_at"],
        status=enquiry["status"],
        expires_at=enquiry["expires_at"],
    )


# ----------------------------------------------------------------------- inbox
def row_to_detail(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "enquiry": row["enquiry"],
        "status": row["status"],
        "row_version": row["row_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "expires_at": row["expires_at"],
        "notice_version": row["notice_version"],
    }


def _row_to_summary(row: sqlite3.Row) -> dict:
    body = row["enquiry"]
    preview = body if len(body) <= 120 else body[:117].rstrip() + "..."
    return {
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
        "preview": preview,
        "status": row["status"],
        "row_version": row["row_version"],
        "created_at": row["created_at"],
    }


def list_enquiries(
    conn: sqlite3.Connection,
    *,
    status: str | None,
    page: int,
    page_size: int,
) -> dict:
    if status is not None and status not in STATUSES:
        raise validation_error({"status": "Choose a valid status filter."})
    if page < 1:
        raise validation_error({"page": "Page must be 1 or greater."})
    if not 1 <= page_size <= 100:
        raise validation_error({"page_size": "Page size must be between 1 and 100."})

    now = clock.iso_now()
    conditions = ["expires_at > ?"]
    params: list = [now]
    if status is not None:
        conditions.append("status = ?")
        params.append(status)
    where = " AND ".join(conditions)

    total = conn.execute(f"SELECT COUNT(*) AS n FROM enquiries WHERE {where}", params).fetchone()["n"]
    rows = conn.execute(
        f"""
        SELECT * FROM enquiries
        WHERE {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, (page - 1) * page_size],
    ).fetchall()

    count_rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM enquiries WHERE expires_at > ? GROUP BY status",
        (now,),
    ).fetchall()
    counts = {"all": 0, "new": 0, "in_progress": 0, "handled": 0}
    for row in count_rows:
        counts[row["status"]] = row["n"]
        counts["all"] += row["n"]

    return {
        "items": [_row_to_summary(row) for row in rows],
        "counts": counts,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_more": page * page_size < total,
    }


def get_enquiry(conn: sqlite3.Connection, enquiry_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM enquiries WHERE id = ? AND expires_at > ?",
        (enquiry_id, clock.iso_now()),
    ).fetchone()
    if row is None:
        raise not_found("That enquiry is not available.")
    return row


def change_status(
    conn: sqlite3.Connection,
    enquiry_id: str,
    *,
    new_status: str,
    expected_row_version: int,
) -> sqlite3.Row:
    row = get_enquiry(conn, enquiry_id)
    if row["row_version"] != expected_row_version:
        raise stale_record()
    allowed = ALLOWED_TRANSITIONS.get(row["status"], set())
    if new_status not in allowed:
        raise invalid_transition(
            f"An enquiry that is {row['status'].replace('_', ' ')} cannot move to "
            f"{new_status.replace('_', ' ')}."
        )
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE enquiries
            SET status = ?, row_version = row_version + 1, updated_at = ?
            WHERE id = ? AND row_version = ? AND expires_at > ?
            """,
            (new_status, clock.iso_now(), enquiry_id, expected_row_version, clock.iso_now()),
        )
        if cursor.rowcount != 1:
            raise stale_record()
    return get_enquiry(conn, enquiry_id)


def delete_enquiry(conn: sqlite3.Connection, enquiry_id: str, *, expected_row_version: int) -> None:
    row = get_enquiry(conn, enquiry_id)
    if row["row_version"] != expected_row_version:
        raise stale_record()
    with transaction(conn):
        cursor = conn.execute("DELETE FROM enquiries WHERE id = ? AND row_version = ?", (enquiry_id, expected_row_version))
        if cursor.rowcount != 1:
            raise stale_record()
        conn.execute(
            "UPDATE enquiry_submissions SET state = 'unavailable' WHERE enquiry_id = ?",
            (enquiry_id,),
        )


def purge_expired(conn: sqlite3.Connection) -> dict:
    """Remove readable personal data whose retention has ended."""
    now = clock.iso_now()
    with transaction(conn):
        conn.execute(
            """
            UPDATE enquiry_submissions SET state = 'unavailable'
            WHERE enquiry_id IN (SELECT id FROM enquiries WHERE expires_at <= ?)
            """,
            (now,),
        )
        removed_enquiries = conn.execute("DELETE FROM enquiries WHERE expires_at <= ?", (now,)).rowcount
        removed_submissions = conn.execute(
            "DELETE FROM enquiry_submissions WHERE expires_at <= ?", (now,)
        ).rowcount
        removed_visitors = conn.execute("DELETE FROM visitor_sessions WHERE expires_at <= ?", (now,)).rowcount
        removed_admins = conn.execute(
            "DELETE FROM admin_sessions WHERE absolute_expires_at <= ?", (now,)
        ).rowcount
    return {
        "enquiries": removed_enquiries,
        "submissions": removed_submissions,
        "visitor_sessions": removed_visitors,
        "admin_sessions": removed_admins,
    }
