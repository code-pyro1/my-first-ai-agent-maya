"""SQLite connection, transaction and migration helpers.

Every connection enables foreign keys, WAL journaling, a bounded busy timeout
and normal synchronous durability. Writes use ``BEGIN IMMEDIATE`` so that
concurrent publication or submission attempts serialise instead of silently
losing an update.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path
from .config import Settings
from .errors import ApiError, STORAGE_BUSY
from .migrations import MIGRATIONS, SCHEMA_VERSION


def connect(settings: Settings) -> sqlite3.Connection:
    conn = sqlite3.connect(
        str(settings.database_path),
        timeout=5.0,
        isolation_level=None,  # explicit transaction control
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    # The data directory is private already; keep the database file private too.
    try:
        os.chmod(settings.database_path, 0o600)
    except OSError:
        pass
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def current_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection) -> int:
    """Apply outstanding migrations exactly once. Returns the schema version."""
    version = current_version(conn)
    for number, _label, statements in MIGRATIONS:
        if number <= version:
            continue
        with transaction(conn):
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
    return current_version(conn)


def map_storage_error(exc: sqlite3.Error) -> ApiError:
    """Translate a low-level storage failure into the shared error envelope."""
    message = str(exc).lower()
    if "locked" in message or "busy" in message:
        return ApiError(
            503,
            STORAGE_BUSY,
            "Local storage is busy. Your entry has been kept; try again in a moment.",
            retryable=True,
            headers={"Retry-After": "2"},
        )
    return ApiError(
        503,
        "STORAGE_UNAVAILABLE",
        "Local storage is unavailable. Nothing was saved.",
        retryable=True,
    )


def database_ready(settings: Settings) -> tuple[bool, str]:
    """Cheap readiness probe used by diagnostics and the CLI check."""
    path: Path = settings.database_path
    if not path.exists():
        return False, "database missing (run bootstrap)"
    try:
        conn = connect(settings)
        try:
            version = current_version(conn)
            row = conn.execute("SELECT COUNT(*) AS n FROM administrators").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return False, f"database unavailable: {exc.__class__.__name__}"
    if version != SCHEMA_VERSION:
        return False, f"schema version {version}, expected {SCHEMA_VERSION}"
    if row["n"] != 1:
        return False, "no administrator account (run create-admin)"
    return True, f"schema {version}, 1 administrator"
