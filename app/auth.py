"""Authentication, sessions and request capabilities.

Separate capabilities are kept for administrators, visitors and the (absent)
model: a prompt is never an access-control mechanism. Administrator and
visitor tokens are random, stored only as hashes, and paired with a CSRF token
derived from the application secret so it survives a page reload.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterator

from fastapi import Depends, Request
from pwdlib import PasswordHash

from . import clock
from .config import Settings, load_secret
from .database import connect, transaction
from .errors import (
    ApiError,
    REQUEST_NOT_ALLOWED,
    SESSION_EXPIRED,
    auth_required,
    request_not_allowed,
    session_expired,
)

ADMIN_COOKIE = "sg_admin_session"
VISITOR_COOKIE = "sg_visitor_session"
CSRF_HEADER = "X-CSRF-Token"

ADMIN_IDLE = timedelta(minutes=30)
ADMIN_ABSOLUTE = timedelta(hours=8)
VISITOR_LIFETIME = timedelta(hours=24)

ADMIN_PASSWORD_MIN = 12

_password_hash = PasswordHash.recommended()


# --------------------------------------------------------------------- hashing
def hash_password(password: str) -> str:
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _password_hash.verify(password, password_hash)
    except Exception:  # malformed hash in storage must not 500
        return False


def validate_password_strength(password: str) -> None:
    if len(password) < ADMIN_PASSWORD_MIN:
        raise ValueError(f"Password must be at least {ADMIN_PASSWORD_MIN} characters.")


# ---------------------------------------------------------------------- tokens
def new_token() -> str:
    """A bearer token with 256 bits of entropy."""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def derive_csrf(secret: bytes, role: str, session_token_hash: str) -> str:
    """Deterministic CSRF token, recoverable from the session alone."""
    message = f"{role}:{session_token_hash}".encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def csrf_hash(csrf_token: str) -> str:
    return hashlib.sha256(csrf_token.encode("utf-8")).hexdigest()


def check_csrf(request: Request, expected: str) -> None:
    provided = request.headers.get(CSRF_HEADER, "")
    if not provided or not hmac.compare_digest(provided, expected):
        raise request_not_allowed("This form could not be verified. Reload the page and try again.")


# --------------------------------------------------------------------- sessions
@dataclass(frozen=True)
class AdminContext:
    administrator_id: str
    username: str
    token_hash: str
    csrf_token: str
    expires_at: str
    absolute_expires_at: str


@dataclass(frozen=True)
class VisitorContext:
    id: str
    csrf_token: str
    expires_at: str


def create_admin_session(conn: sqlite3.Connection, settings: Settings, admin_row: sqlite3.Row) -> tuple[str, str, str]:
    secret = load_secret(settings)
    token = new_token()
    hashed = token_hash(token)
    csrf = derive_csrf(secret, "admin", hashed)
    now = clock.now()
    absolute = clock.to_iso(now + ADMIN_ABSOLUTE)
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO admin_sessions
                (token_hash, administrator_id, csrf_token_hash, created_at,
                 last_seen_at, absolute_expires_at, credentials_version)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hashed,
                admin_row["id"],
                csrf_hash(csrf),
                clock.to_iso(now),
                clock.to_iso(now),
                absolute,
                admin_row["credentials_version"],
            ),
        )
    return token, csrf, absolute


def create_visitor_session(conn: sqlite3.Connection, settings: Settings) -> tuple[str, VisitorContext]:
    secret = load_secret(settings)
    token = new_token()
    hashed = token_hash(token)
    csrf = derive_csrf(secret, "visitor", hashed)
    session_id = str(uuid.uuid4())
    now = clock.now()
    expires = clock.to_iso(now + VISITOR_LIFETIME)
    epoch = conn.execute("SELECT instance_epoch FROM app_state WHERE id = 1").fetchone()[0]
    with transaction(conn):
        conn.execute(
            """
            INSERT INTO visitor_sessions (id, token_hash, csrf_token_hash, created_at, expires_at, instance_epoch)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, hashed, csrf_hash(csrf), clock.to_iso(now), expires, epoch),
        )
    return token, VisitorContext(id=session_id, csrf_token=csrf, expires_at=expires)


def _expired(value: str) -> bool:
    return clock.from_iso(value) <= clock.now()


def resolve_admin(conn: sqlite3.Connection, settings: Settings, token: str) -> AdminContext:
    hashed = token_hash(token)
    row = conn.execute(
        """
        SELECT s.token_hash, s.csrf_token_hash, s.last_seen_at, s.absolute_expires_at,
               s.credentials_version, a.id AS administrator_id, a.username,
               a.credentials_version AS current_credentials_version
        FROM admin_sessions s
        JOIN administrators a ON a.id = s.administrator_id
        WHERE s.token_hash = ?
        """,
        (hashed,),
    ).fetchone()
    if row is None:
        raise auth_required()
    if row["credentials_version"] != row["current_credentials_version"]:
        raise session_expired("Your session is no longer valid. Sign in again.")
    if _expired(row["absolute_expires_at"]):
        with transaction(conn):
            conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (hashed,))
        raise session_expired()
    idle_deadline = clock.from_iso(row["last_seen_at"]) + ADMIN_IDLE
    if clock.now() >= idle_deadline:
        with transaction(conn):
            conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (hashed,))
        raise session_expired("Your session timed out. Sign in again.")

    if clock.now() - clock.from_iso(row["last_seen_at"]) > timedelta(seconds=60):
        with transaction(conn):
            conn.execute(
                "UPDATE admin_sessions SET last_seen_at = ? WHERE token_hash = ?",
                (clock.iso_now(), hashed),
            )

    secret = load_secret(settings)
    csrf = derive_csrf(secret, "admin", hashed)
    if not hmac.compare_digest(csrf_hash(csrf), row["csrf_token_hash"]):
        raise session_expired("Your session is no longer valid. Sign in again.")
    return AdminContext(
        administrator_id=row["administrator_id"],
        username=row["username"],
        token_hash=hashed,
        csrf_token=csrf,
        expires_at=clock.to_iso(clock.from_iso(row["last_seen_at"]) + ADMIN_IDLE),
        absolute_expires_at=row["absolute_expires_at"],
    )


def resolve_visitor(conn: sqlite3.Connection, settings: Settings, token: str) -> VisitorContext:
    hashed = token_hash(token)
    row = conn.execute(
        """
        SELECT id, token_hash, csrf_token_hash, expires_at, instance_epoch
        FROM visitor_sessions WHERE token_hash = ?
        """,
        (hashed,),
    ).fetchone()
    if row is None:
        raise auth_required("Start a visitor session to continue.")
    epoch = conn.execute("SELECT instance_epoch FROM app_state WHERE id = 1").fetchone()[0]
    if row["instance_epoch"] != epoch:
        raise session_expired("This demo has been reset. Please start again.")
    if _expired(row["expires_at"]):
        with transaction(conn):
            conn.execute("DELETE FROM visitor_sessions WHERE id = ?", (row["id"],))
        raise session_expired("Your visitor session has expired. Please start again.")

    secret = load_secret(settings)
    csrf = derive_csrf(secret, "visitor", hashed)
    if not hmac.compare_digest(csrf_hash(csrf), row["csrf_token_hash"]):
        raise session_expired("Your visitor session has expired. Please start again.")
    return VisitorContext(id=row["id"], csrf_token=csrf, expires_at=row["expires_at"])


# ------------------------------------------------------------------ throttling
class LoginThrottle:
    """Bounded in-memory failure counter: 5 failures in 15 minutes -> cooldown."""

    WINDOW = 15 * 60
    LIMIT = 5
    COOLDOWN = 15 * 60

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}
        self._cooldown_until: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(username: str, client: str) -> str:
        return f"{username.strip().lower()}|{client}"

    def retry_after(self, username: str, client: str) -> int:
        key = self._key(username, client)
        with self._lock:
            until = self._cooldown_until.get(key, 0.0)
            remaining = int(until - time.monotonic())
        return max(0, remaining)

    def record_failure(self, username: str, client: str) -> None:
        key = self._key(username, client)
        now = time.monotonic()
        with self._lock:
            recent = [stamp for stamp in self._failures.get(key, []) if now - stamp < self.WINDOW]
            recent.append(now)
            self._failures[key] = recent
            if len(recent) >= self.LIMIT:
                self._cooldown_until[key] = now + self.COOLDOWN
                self._failures[key] = []

    def clear(self, username: str, client: str) -> None:
        key = self._key(username, client)
        with self._lock:
            self._failures.pop(key, None)
            self._cooldown_until.pop(key, None)


# --------------------------------------------------------------- dependencies
def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.settings)
    try:
        yield conn
    finally:
        conn.close()


def require_admin(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> AdminContext:
    token = request.cookies.get(ADMIN_COOKIE)
    if not token:
        raise auth_required()
    return resolve_admin(conn, settings, token)


def require_visitor(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> VisitorContext:
    token = request.cookies.get(VISITOR_COOKIE)
    if not token:
        raise auth_required("Start a visitor session to continue.")
    return resolve_visitor(conn, settings, token)


def set_session_cookie(response, name: str, token: str, max_age: int) -> None:
    # Secure=False is intentional for the explicitly loopback-only HTTP demo.
    response.set_cookie(
        key=name,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="strict",
        secure=False,
        path="/",
    )


def clear_session_cookie(response, name: str) -> None:
    response.delete_cookie(key=name, path="/", httponly=True, samesite="strict", secure=False)


def require_origin(request: Request, settings: Settings) -> None:
    """Exact Origin for browser mutations; a missing Origin is refused."""
    origin = request.headers.get("origin")
    if origin is None or origin.rstrip("/") != settings.origin:
        raise request_not_allowed("This request came from an unrecognised page.")


def require_json_content_type(request: Request) -> None:
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("application/json"):
        raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Expected an application/json request.")


def host_is_allowed(request: Request, settings: Settings) -> bool:
    host = request.headers.get("host", "")
    allowed = {f"{settings.host}:{settings.port}", f"localhost:{settings.port}", f"[::1]:{settings.port}"}
    return host in allowed
