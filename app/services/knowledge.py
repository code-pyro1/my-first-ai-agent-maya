"""Document lifecycle: upload, preview, publish, withdraw, delete (F01/F02).

The document's ``active_version_id`` pointer is the only publication
authority (PRD section 8.5). Drafts live only as ``document_versions`` rows
with chunks; nothing a visitor can reach reads them until an explicit
publication transaction points the active pointer at a ready version and
increments the global knowledge revision in the same commit.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import uuid
from pathlib import Path

from .. import clock
from ..adapters.document_parsers import EXTENSION_MEDIA_TYPES, sniff_extension
from ..config import Settings
from ..database import transaction
from ..errors import (
    DOCUMENT_LIMIT_EXCEEDED,
    DUPLICATE_DOCUMENT,
    EMBEDDING_INCOMPATIBLE,
    FILE_TOO_LARGE,
    MODEL_UNAVAILABLE,
    PENDING_VERSION_EXISTS,
    UNSUPPORTED_FILE,
    VALIDATION_ERROR,
    ApiError,
    invalid_transition,
    not_found,
    stale_record,
    validation_error,
)

logger = logging.getLogger("studioguide.knowledge")

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILENAME_LENGTH = 255
MAX_TITLE_LENGTH = 120
MAX_DOCUMENTS = 50
MAX_QUEUED_VERSIONS = 10
MAX_RETAINED_CHARS = 2_000_000
MAX_RETAINED_CHUNKS = 5_000

ACTIVE_STATES = ("queued", "extracting", "embedding")
RETAINED_STATES = ("queued", "extracting", "embedding", "ready", "failed")


# ------------------------------------------------------------------------ misc
def _now() -> str:
    return clock.iso_now()


def safe_display_filename(filename: str) -> str:
    """Reduce an uploaded name to a display-safe label (never used as a path)."""
    name = Path(filename.replace("\\", "/")).name.strip()
    if not name:
        name = "uploaded-file"
    return name[:MAX_FILENAME_LENGTH]


def validate_title(title: str) -> str:
    cleaned = (title or "").strip()
    if not cleaned:
        raise validation_error({"title": "Give the document a title."})
    if len(cleaned) > MAX_TITLE_LENGTH:
        raise validation_error(
            {"title": f"Title must be {MAX_TITLE_LENGTH} characters or fewer."}
        )
    return cleaned


def storage_path(settings: Settings, key: str) -> Path:
    """Resolve a generated storage key inside the private uploads directory."""
    base = settings.uploads_dir.resolve()
    target = (base / key).resolve()
    if base not in target.parents and target != base:
        raise ApiError(500, "INTERNAL_ERROR", "Invalid storage location.", retryable=True)
    return target


def delete_private_file(settings: Settings, key: str | None) -> bool:
    """Best-effort removal of one private upload. Returns True when gone."""
    if not key:
        return True
    try:
        target = storage_path(settings, key)
    except ApiError:
        return False
    try:
        target.unlink(missing_ok=True)
    except OSError:
        logger.warning("private upload cleanup failed key=%s", key)
        return False
    return True


def _store_private_file(settings: Settings, version_id: str, extension: str, data: bytes) -> str:
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)
    key = f"{version_id}{extension}"
    target = storage_path(settings, key)
    target.write_bytes(data)
    try:
        target.chmod(0o600)
    except OSError:
        pass
    return key


# --------------------------------------------------------------------- queries
def get_document(conn: sqlite3.Connection, document_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
    if row is None:
        raise not_found("That document is not available.")
    return row


def get_version(conn: sqlite3.Connection, version_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM document_versions WHERE id = ?", (version_id,)
    ).fetchone()
    if row is None:
        raise not_found("That document version is not available.")
    return row


def _check_row_version(row: sqlite3.Row, expected: int) -> None:
    if row["row_version"] != expected:
        raise stale_record()


def version_summary(row: sqlite3.Row) -> dict:
    try:
        warnings = json.loads(row["warnings_json"] or "[]")
    except (ValueError, TypeError):
        warnings = []
    return {
        "id": row["id"],
        "document_id": row["document_id"],
        "version_number": row["version_number"],
        "original_filename": row["original_filename"] or "",
        "media_type": row["media_type"],
        "byte_size": row["byte_size"],
        "processing_state": row["processing_state"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "extracted_character_count": row["extracted_character_count"],
        "total_chunks": row["total_chunks"],
        "completed_chunks": row["completed_chunks"],
        "created_at": row["created_at"],
        "published_at": row["published_at"],
        "warnings": warnings,
    }


def _version_by_id(conn: sqlite3.Connection, version_id: str | None) -> dict | None:
    if not version_id:
        return None
    row = conn.execute(
        "SELECT * FROM document_versions WHERE id = ?", (version_id,)
    ).fetchone()
    return version_summary(row) if row else None


def publication_state(row: sqlite3.Row) -> str:
    if row["deleted_at"]:
        return "deleted"
    if row["active_version_id"]:
        return "published"
    if row["review_version_id"]:
        return "unpublished"
    return "not_published"


def permitted_actions(row: sqlite3.Row, versions: dict) -> list[str]:
    actions: list[str] = []
    if row["deleted_at"]:
        if row["cleanup_state"] != "complete":
            actions.append("cleanup")
        return actions
    pending = versions.get("pending_version")
    review = versions.get("review_version")
    active = versions.get("active_version")
    if pending and pending["processing_state"] == "ready":
        actions.append("publish_pending")
    if pending and pending["processing_state"] == "failed":
        actions.append("retry_pending")
    if pending:
        actions.append("discard_pending")
    if review and review["processing_state"] == "ready":
        actions.append("publish_review")
    if active:
        actions.append("unpublish")
    if not pending:
        actions.append("upload_replacement")
    actions.append("delete")
    return actions


def document_detail(conn: sqlite3.Connection, document_id: str) -> dict:
    row = get_document(conn, document_id)
    versions = {
        "active_version": _version_by_id(conn, row["active_version_id"]),
        "pending_version": _version_by_id(conn, row["pending_version_id"]),
        "review_version": _version_by_id(conn, row["review_version_id"]),
    }
    deleted = row["deleted_at"] is not None
    cleanup_complete = row["cleanup_state"] == "complete"
    if deleted and cleanup_complete:
        raise not_found("That document is not available.")
    detail: dict = {
        "id": row["id"],
        "title": row["title"],
        "row_version": row["row_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "cleanup_state": row["cleanup_state"],
        "publication_state": publication_state(row),
        **versions,
        "permitted_actions": permitted_actions(row, versions),
    }
    if deleted:
        detail.update(
            {
                "active_version": None,
                "pending_version": None,
                "review_version": None,
                "permitted_actions": permitted_actions(row, versions),
            }
        )
    return detail


def list_documents(conn: sqlite3.Connection, *, page: int, page_size: int) -> dict:
    if page < 1:
        raise validation_error({"page": "Page must be 1 or greater."})
    if not 1 <= page_size <= 100:
        raise validation_error({"page_size": "Page size must be between 1 and 100."})
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE deleted_at IS NULL"
    ).fetchone()["n"]
    rows = conn.execute(
        """
        SELECT * FROM documents WHERE deleted_at IS NULL
        ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?
        """,
        (page_size, (page - 1) * page_size),
    ).fetchall()
    items = []
    for row in rows:
        detail = document_detail(conn, row["id"])
        items.append(
            {
                "id": detail["id"],
                "title": detail["title"],
                "row_version": detail["row_version"],
                "publication_state": detail["publication_state"],
                "active_version": detail["active_version"],
                "pending_version": detail["pending_version"],
                "review_version": detail["review_version"],
                # The admin page decides which buttons to draw solely from
                # permitted_actions; omitting it here silently removed every
                # action button (publish/retry/…) from the documents list.
                "permitted_actions": detail["permitted_actions"],
                "updated_at": detail["updated_at"],
            }
        )
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "has_more": page * page_size < total,
    }


def corpus_counts(conn: sqlite3.Connection) -> dict:
    placeholders = ", ".join("?" for _ in RETAINED_STATES)
    row = conn.execute(
        f"""
        SELECT
          (SELECT COUNT(*) FROM documents WHERE deleted_at IS NULL) AS documents,
          (SELECT COUNT(*) FROM documents WHERE deleted_at IS NULL AND active_version_id IS NOT NULL) AS published,
          (SELECT COUNT(*) FROM document_versions WHERE processing_state IN ({placeholders})) AS queued,
          (SELECT COALESCE(SUM(extracted_character_count), 0) FROM document_versions
             WHERE processing_state IN ({placeholders})) AS retained_chars,
          (SELECT COUNT(*) FROM chunks c JOIN document_versions v ON v.id = c.version_id
             WHERE v.processing_state IN ({placeholders})) AS retained_chunks
        """,
        (*RETAINED_STATES, *RETAINED_STATES, *RETAINED_STATES),
    ).fetchone()
    return {
        "documents": row["documents"],
        "published": row["published"],
        "queued_versions": row["queued"],
        "retained_chars": row["retained_chars"],
        "retained_chunks": row["retained_chunks"],
    }


# ---------------------------------------------------------------------- upload
def _validate_upload_bytes(data: bytes, extension: str) -> None:
    if not data:
        raise validation_error({"file": "Choose a file to upload."})
    if len(data) > MAX_FILE_BYTES:
        raise ApiError(
            413,
            FILE_TOO_LARGE,
            f"That file is {len(data) / 1024 / 1024:.1f} MiB. The limit is 10 MiB per file.",
        )
    if extension not in EXTENSION_MEDIA_TYPES:
        raise ApiError(
            415,
            UNSUPPORTED_FILE,
            "Supported files are PDF with readable text, DOCX and UTF-8 TXT.",
        )
    detected = sniff_extension(data[:4096] if extension == ".txt" else data)
    if detected != extension:
        raise ApiError(
            415,
            UNSUPPORTED_FILE,
            "That file does not look like the format its name suggests. "
            "Upload a PDF with readable text, a DOCX or a UTF-8 TXT file.",
        )


def _duplicate_error(conn: sqlite3.Connection, source_hash: str) -> ApiError | None:
    placeholders = ", ".join("?" for _ in RETAINED_STATES)
    row = conn.execute(
        f"""
        SELECT v.id AS version_id, v.document_id AS document_id, d.title AS title
        FROM document_versions v JOIN documents d ON d.id = v.document_id
        WHERE v.source_hash = ? AND v.processing_state IN ({placeholders})
          AND d.deleted_at IS NULL
        ORDER BY v.created_at ASC LIMIT 1
        """,
        (source_hash, *RETAINED_STATES),
    ).fetchone()
    if row is None:
        return None
    return ApiError(
        409,
        DUPLICATE_DOCUMENT,
        "These exact file contents are already part of “%s”. No duplicate was created."
        % row["title"],
        details={
            "document_id": row["document_id"],
            "version_id": row["version_id"],
            "title": row["title"],
        },
    )


def _check_queue_capacity(conn: sqlite3.Connection) -> None:
    placeholders = ", ".join("?" for _ in ACTIVE_STATES)
    queued = conn.execute(
        f"SELECT COUNT(*) AS n FROM document_versions WHERE processing_state IN ({placeholders})",
        ACTIVE_STATES,
    ).fetchone()["n"]
    if queued >= MAX_QUEUED_VERSIONS:
        raise ApiError(
            409,
            DOCUMENT_LIMIT_EXCEEDED,
            "The document queue is full while local processing catches up. Try again shortly.",
            retryable=True,
        )


def _insert_version(
    conn: sqlite3.Connection,
    *,
    document_id: str,
    version_number: int,
    filename: str,
    extension: str,
    source_hash: str,
    storage_key: str,
    byte_size: int,
) -> str:
    version_id = str(uuid.uuid4())
    conn.execute(
        """
        INSERT INTO document_versions
            (id, document_id, version_number, original_filename, media_type,
             source_hash, private_storage_key, byte_size, processing_state,
             job_token, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
        """,
        (
            version_id,
            document_id,
            version_number,
            filename,
            EXTENSION_MEDIA_TYPES[extension],
            source_hash,
            storage_key,
            byte_size,
            str(uuid.uuid4()),
            _now(),
        ),
    )
    return version_id


def create_document(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    title: str,
    filename: str,
    extension: str,
    data: bytes,
) -> dict:
    """Store a first upload as a queued draft version (never published)."""
    clean_title = validate_title(title)
    _validate_upload_bytes(data, extension)
    display_name = safe_display_filename(filename)
    source_hash = hashlib.sha256(data).hexdigest()
    document_id = str(uuid.uuid4())
    version_id = str(uuid.uuid4())
    extension = extension.lower()
    key = _store_private_file(settings, version_id, extension, data)
    try:
        with transaction(conn):
            duplicate = _duplicate_error(conn, source_hash)
            if duplicate is not None:
                raise duplicate
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE deleted_at IS NULL"
            ).fetchone()["n"]
            if count >= MAX_DOCUMENTS:
                raise ApiError(
                    409,
                    DOCUMENT_LIMIT_EXCEEDED,
                    f"The demo holds at most {MAX_DOCUMENTS} documents. Delete one before adding another.",
                )
            _check_queue_capacity(conn)
            now = _now()
            conn.execute(
                """
                INSERT INTO documents
                    (id, title, active_version_id, pending_version_id, review_version_id,
                     row_version, created_at, updated_at, deleted_at, cleanup_state)
                VALUES (?, ?, NULL, ?, NULL, 1, ?, ?, NULL, 'complete')
                """,
                (document_id, clean_title, version_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO document_versions
                    (id, document_id, version_number, original_filename, media_type,
                     source_hash, private_storage_key, byte_size, processing_state,
                     job_token, created_at)
                VALUES (?, ?, 1, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    version_id,
                    document_id,
                    display_name,
                    EXTENSION_MEDIA_TYPES[extension],
                    source_hash,
                    key,
                    len(data),
                    str(uuid.uuid4()),
                    now,
                ),
            )
    except BaseException:
        delete_private_file(settings, key)
        raise
    return {"document_id": document_id, "version_id": version_id, "processing_state": "queued"}


def create_replacement_version(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    document_id: str,
    expected_row_version: int,
    filename: str,
    extension: str,
    data: bytes,
) -> dict:
    """Queue one pending replacement on an existing document (F02)."""
    _validate_upload_bytes(data, extension)
    display_name = safe_display_filename(filename)
    source_hash = hashlib.sha256(data).hexdigest()
    extension = extension.lower()
    version_id = str(uuid.uuid4())
    row = get_document(conn, document_id)
    if row["deleted_at"]:
        raise not_found("That document is not available.")
    key = _store_private_file(settings, version_id, extension, data)
    try:
        with transaction(conn):
            current = get_document(conn, document_id)
            _check_row_version(current, expected_row_version)
            if current["pending_version_id"]:
                raise ApiError(
                    409,
                    PENDING_VERSION_EXISTS,
                    "A replacement is already being prepared for this document. "
                    "Continue with it or discard it first.",
                )
            duplicate = _duplicate_error(conn, source_hash)
            if duplicate is not None:
                raise duplicate
            _check_queue_capacity(conn)
            next_number = conn.execute(
                "SELECT COALESCE(MAX(version_number), 0) + 1 AS n FROM document_versions WHERE document_id = ?",
                (document_id,),
            ).fetchone()["n"]
            conn.execute(
                """
                INSERT INTO document_versions
                    (id, document_id, version_number, original_filename, media_type,
                     source_hash, private_storage_key, byte_size, processing_state,
                     job_token, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    version_id,
                    document_id,
                    next_number,
                    display_name,
                    EXTENSION_MEDIA_TYPES[extension],
                    source_hash,
                    key,
                    len(data),
                    str(uuid.uuid4()),
                    _now(),
                ),
            )
            conn.execute(
                """
                UPDATE documents SET pending_version_id = ?, row_version = row_version + 1,
                    updated_at = ? WHERE id = ? AND row_version = ?
                """,
                (version_id, _now(), document_id, expected_row_version),
            )
    except BaseException:
        delete_private_file(settings, key)
        raise
    return {"document_id": document_id, "version_id": version_id, "processing_state": "queued"}


# ------------------------------------------------------------------- lifecycle
def retry_version(
    conn: sqlite3.Connection, *, version_id: str, expected_row_version: int
) -> dict:
    """Requeue a failed pending version with a fresh job token (F01-R06)."""
    version = get_version(conn, version_id)
    document = get_document(conn, version["document_id"])
    with transaction(conn):
        current = get_document(conn, document["id"])
        _check_row_version(current, expected_row_version)
        if current["deleted_at"] or current["pending_version_id"] != version_id:
            raise invalid_transition("Only the current pending version can be retried.")
        if version["processing_state"] != "failed":
            raise invalid_transition("Only a failed version can be retried.")
        conn.execute("DELETE FROM chunks WHERE version_id = ?", (version_id,))
        conn.execute(
            """
            UPDATE document_versions
            SET processing_state = 'queued', job_token = ?, error_code = NULL,
                error_message = NULL, completed_chunks = 0, total_chunks = 0
            WHERE id = ?
            """,
            (str(uuid.uuid4()), version_id),
        )
        conn.execute(
            "UPDATE documents SET row_version = row_version + 1, updated_at = ? WHERE id = ?",
            (_now(), current["id"]),
        )
    return {"version_id": version_id, "processing_state": "queued"}


def discard_pending(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    document_id: str,
    expected_row_version: int,
) -> dict:
    """Remove the pending draft; the active/review version stays intact."""
    storage_key: str | None = None
    with transaction(conn):
        current = get_document(conn, document_id)
        _check_row_version(current, expected_row_version)
        if current["deleted_at"]:
            raise not_found("That document is not available.")
        pending_id = current["pending_version_id"]
        if not pending_id:
            raise invalid_transition("There is no pending version to discard.")
        version = get_version(conn, pending_id)
        storage_key = version["private_storage_key"]
        conn.execute("DELETE FROM chunks WHERE version_id = ?", (pending_id,))
        conn.execute(
            """
            UPDATE document_versions SET processing_state = 'revoked',
                revoked_at = ?, private_storage_key = NULL, original_filename = NULL
            WHERE id = ?
            """,
            (_now(), pending_id),
        )
        conn.execute(
            """
            UPDATE documents SET pending_version_id = NULL, row_version = row_version + 1,
                updated_at = ? WHERE id = ? AND row_version = ?
            """,
            (_now(), document_id, expected_row_version),
        )
    delete_private_file(settings, storage_key)
    return document_detail(conn, document_id)


def _purge_version_locked(conn: sqlite3.Connection, version_id: str) -> str | None:
    """Delete a version's derived content inside the caller's transaction."""
    row = conn.execute(
        "SELECT private_storage_key FROM document_versions WHERE id = ?", (version_id,)
    ).fetchone()
    conn.execute("DELETE FROM chunks WHERE version_id = ?", (version_id,))
    conn.execute(
        """
        UPDATE document_versions SET processing_state = 'purged', purged_at = ?,
            original_filename = NULL, private_storage_key = NULL, embedding_fingerprint = NULL,
            extracted_character_count = 0, warnings_json = NULL
        WHERE id = ?
        """,
        (_now(), version_id),
    )
    return row["private_storage_key"] if row else None


def _current_fingerprint(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT embedding_fingerprint FROM app_state WHERE id = 1"
    ).fetchone()
    return row[0] if row else None


def _bump_revision_locked(conn: sqlite3.Connection) -> int:
    conn.execute(
        "UPDATE app_state SET knowledge_revision = knowledge_revision + 1, updated_at = ? WHERE id = 1",
        (_now(),),
    )
    row = conn.execute("SELECT knowledge_revision FROM app_state WHERE id = 1").fetchone()
    return int(row[0])


def _chunk_dimension(conn: sqlite3.Connection, version_id: str) -> int:
    row = conn.execute(
        "SELECT embedding_dimension FROM chunks WHERE version_id = ? LIMIT 1", (version_id,)
    ).fetchone()
    return int(row[0]) if row and row[0] else 0


def publish_version(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    document_id: str,
    version_id: str,
    expected_row_version: int,
    acknowledged_publication: bool,
    gateway,
) -> dict:
    """Manually publish a ready version (the F01 publication transaction)."""
    if not acknowledged_publication:
        raise validation_error(
            {"acknowledged_publication": "Confirm that published excerpts may be shown to visitors."}
        )
    purged_keys: list[str | None] = []
    revision = 0
    with transaction(conn):
        document = get_document(conn, document_id)
        _check_row_version(document, expected_row_version)
        if document["deleted_at"]:
            raise not_found("That document is not available.")
        target = get_version(conn, version_id)
        if target["document_id"] != document_id:
            raise not_found("That document version is not available.")
        is_pending = document["pending_version_id"] == version_id
        is_review = document["review_version_id"] == version_id
        if not (is_pending or is_review):
            raise invalid_transition(
                "Only the pending replacement or the unpublished review version can be published."
            )
        if target["processing_state"] != "ready":
            raise invalid_transition("This version is not ready to publish yet.")
        if target["total_chunks"] <= 0 or target["completed_chunks"] != target["total_chunks"]:
            raise invalid_transition("This version does not have complete embeddings yet.")
        incomplete = conn.execute(
            "SELECT COUNT(*) AS n FROM chunks WHERE version_id = ? AND embedding_json IS NULL",
            (version_id,),
        ).fetchone()["n"]
        if incomplete:
            raise invalid_transition("This version does not have complete embeddings yet.")
        stored = _current_fingerprint(conn)
        if target["embedding_fingerprint"] != stored:
            raise ApiError(
                503,
                EMBEDDING_INCOMPATIBLE,
                "This version's embeddings do not match the configured embedding model. "
                "Run the local reindex step before publishing.",
                retryable=True,
            )
        dimension = _chunk_dimension(conn, version_id)
        try:
            configured = gateway.configured_fingerprint(dimension)
        except Exception as exc:  # model down/missing at publish time stays explicit
            from ..adapters.local_models import ModelMissing, ModelUnavailable

            if isinstance(exc, ModelMissing):
                raise ApiError(
                    503,
                    "MODEL_MISSING",
                    "The embedding model is not installed, so publication cannot be verified.",
                    retryable=True,
                ) from exc
            if isinstance(exc, ModelUnavailable):
                raise ApiError(
                    503,
                    MODEL_UNAVAILABLE,
                    "The local model service is unavailable, so publication cannot be verified.",
                    retryable=True,
                ) from exc
            raise
        if configured != stored:
            raise ApiError(
                503,
                EMBEDDING_INCOMPATIBLE,
                "The configured embedding model no longer matches the stored corpus. "
                "Run the local reindex step before publishing.",
                retryable=True,
            )
        now = _now()
        if is_pending:
            for obsolete_id in (document["active_version_id"], document["review_version_id"]):
                if obsolete_id and obsolete_id != version_id:
                    purged_keys.append(_purge_version_locked(conn, obsolete_id))
            conn.execute(
                """
                UPDATE documents SET active_version_id = ?, pending_version_id = NULL,
                    review_version_id = NULL, row_version = row_version + 1, updated_at = ?
                WHERE id = ? AND row_version = ?
                """,
                (version_id, now, document_id, expected_row_version),
            )
        else:
            conn.execute(
                """
                UPDATE documents SET active_version_id = ?, review_version_id = NULL,
                    row_version = row_version + 1, updated_at = ?
                WHERE id = ? AND row_version = ?
                """,
                (version_id, now, document_id, expected_row_version),
            )
        conn.execute(
            "UPDATE document_versions SET published_at = ? WHERE id = ?", (now, version_id)
        )
        revision = _bump_revision_locked(conn)
    for key in purged_keys:
        delete_private_file(settings, key)
    detail = document_detail(conn, document_id)
    detail["knowledge_revision"] = revision
    return detail


def unpublish_document(
    conn: sqlite3.Connection, *, document_id: str, expected_row_version: int
) -> dict:
    """Withdraw a published document, keeping it privately reviewable."""
    with transaction(conn):
        document = get_document(conn, document_id)
        _check_row_version(document, expected_row_version)
        if document["deleted_at"]:
            raise not_found("That document is not available.")
        if not document["active_version_id"]:
            raise invalid_transition("This document is not published.")
        conn.execute(
            """
            UPDATE documents SET review_version_id = active_version_id, active_version_id = NULL,
                row_version = row_version + 1, updated_at = ?
            WHERE id = ? AND row_version = ?
            """,
            (_now(), document_id, expected_row_version),
        )
        revision = _bump_revision_locked(conn)
    detail = document_detail(conn, document_id)
    detail["knowledge_revision"] = revision
    return detail


def _finish_cleanup(
    conn: sqlite3.Connection,
    settings: Settings,
    document_id: str,
    storage_keys: list[str | None],
) -> str:
    """Attempt file removal; persist the outcome truthfully (F02-R05)."""
    remaining = [key for key in storage_keys if key and not delete_private_file(settings, key)]
    state = "complete" if not remaining else "failed"
    with transaction(conn):
        if state == "complete":
            conn.execute(
                """
                UPDATE document_versions SET original_filename = NULL,
                    private_storage_key = NULL, embedding_fingerprint = NULL,
                    extracted_character_count = 0, warnings_json = NULL
                WHERE document_id = ?
                """,
                (document_id,),
            )
        conn.execute(
            "UPDATE documents SET cleanup_state = ? WHERE id = ?", (state, document_id)
        )
    return state


def delete_document(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    document_id: str,
    expected_row_version: int,
) -> dict:
    """Revoke a document immediately, then remove private files."""
    storage_keys: list[str | None] = []
    with transaction(conn):
        document = get_document(conn, document_id)
        _check_row_version(document, expected_row_version)
        if document["deleted_at"]:
            raise invalid_transition("This document has already been deleted.")
        now = _now()
        rows = conn.execute(
            "SELECT private_storage_key FROM document_versions WHERE document_id = ?",
            (document_id,),
        ).fetchall()
        storage_keys = [row["private_storage_key"] for row in rows]
        conn.execute(
            "DELETE FROM chunks WHERE version_id IN "
            "(SELECT id FROM document_versions WHERE document_id = ?)",
            (document_id,),
        )
        conn.execute(
            """
            UPDATE document_versions SET processing_state = 'revoked', revoked_at = ?
            WHERE document_id = ? AND processing_state != 'purged'
            """,
            (now, document_id),
        )
        conn.execute(
            """
            UPDATE documents SET active_version_id = NULL, pending_version_id = NULL,
                review_version_id = NULL, deleted_at = ?, cleanup_state = 'pending',
                row_version = row_version + 1, updated_at = ?
            WHERE id = ? AND row_version = ?
            """,
            (now, now, document_id, expected_row_version),
        )
        revision = _bump_revision_locked(conn)
    cleanup_state = _finish_cleanup(conn, settings, document_id, storage_keys)
    try:
        detail = document_detail(conn, document_id)
    except ApiError:
        detail = _deleted_detail(conn, document_id, cleanup_state)
    detail["knowledge_revision"] = revision
    detail["cleanup_state"] = cleanup_state
    return detail


def _deleted_detail(conn: sqlite3.Connection, document_id: str, cleanup_state: str) -> dict:
    """Minimal truthful payload once a deleted document is fully cleaned up."""
    row = get_document(conn, document_id)
    return {
        "id": row["id"],
        "title": row["title"],
        "row_version": row["row_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "cleanup_state": cleanup_state,
        "publication_state": "deleted",
        "active_version": None,
        "pending_version": None,
        "review_version": None,
        "permitted_actions": permitted_actions(row, {
            "pending_version": None, "review_version": None, "active_version": None}),
    }


def retry_cleanup(
    conn: sqlite3.Connection, settings: Settings, *, document_id: str, expected_row_version: int
) -> dict:
    document = get_document(conn, document_id)
    _check_row_version(document, expected_row_version)
    if not document["deleted_at"]:
        raise invalid_transition("This document has not been deleted.")
    keys = [
        row["private_storage_key"]
        for row in conn.execute(
            "SELECT private_storage_key FROM document_versions WHERE document_id = ?",
            (document_id,),
        ).fetchall()
    ]
    state = _finish_cleanup(conn, settings, document_id, keys)
    try:
        detail = document_detail(conn, document_id)
    except ApiError:
        detail = _deleted_detail(conn, document_id, state)
    detail["cleanup_state"] = state
    return detail


# --------------------------------------------------------------------- preview
def preview_version(
    conn: sqlite3.Connection, version_id: str, *, page: int, page_size: int
) -> dict:
    """Paginated extracted chunks for administrator review (F01-R03)."""
    if page < 1:
        raise validation_error({"page": "Page must be 1 or greater."})
    if not 1 <= page_size <= 100:
        raise validation_error({"page_size": "Page size must be between 1 and 100."})
    version = get_version(conn, version_id)
    summary = version_summary(version)
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM chunks WHERE version_id = ?", (version_id,)
    ).fetchone()["n"]
    rows = conn.execute(
        """
        SELECT ordinal, text, location_kind, location_label FROM chunks
        WHERE version_id = ? ORDER BY ordinal ASC LIMIT ? OFFSET ?
        """,
        (version_id, page_size, (page - 1) * page_size),
    ).fetchall()
    return {
        "version_id": version_id,
        "document_id": version["document_id"],
        "processing_state": version["processing_state"],
        "error_code": version["error_code"],
        "error_message": version["error_message"],
        "total_chunks": total,
        "completed_chunks": version["completed_chunks"],
        "warnings": summary["warnings"],
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size if total else 0,
        "has_more": page * page_size < total,
        "items": [
            {
                "ordinal": row["ordinal"],
                "text": row["text"],
                "location_kind": row["location_kind"],
                "location_label": row["location_label"],
            }
            for row in rows
        ],
    }


# ------------------------------------------------------- retrieval eligibility
def knowledge_revision(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT knowledge_revision FROM app_state WHERE id = 1").fetchone()
    return int(row[0]) if row else 0


def stored_fingerprint(conn: sqlite3.Connection) -> str | None:
    return _current_fingerprint(conn)


def active_snapshot(conn: sqlite3.Connection) -> tuple[int, list[dict]]:
    """One consistent read of the published corpus (PRD section 7.3 step 1).

    The caller runs this inside a short read transaction and closes it before
    any model work begins.
    """
    revision = knowledge_revision(conn)
    rows = conn.execute(
        """
        SELECT c.id AS chunk_id, c.version_id AS version_id, c.text AS text,
               c.location_label AS location_label, c.embedding_json AS embedding_json,
               c.embedding_dimension AS dimension, d.id AS document_id, d.title AS title
        FROM chunks c
        JOIN document_versions v ON v.id = c.version_id
        JOIN documents d ON d.id = v.document_id
        WHERE d.active_version_id = v.id AND v.processing_state = 'ready'
          AND d.deleted_at IS NULL AND c.embedding_json IS NOT NULL
        ORDER BY d.title ASC, c.ordinal ASC
        """
    ).fetchall()
    snapshot = []
    for row in rows:
        try:
            vector = json.loads(row["embedding_json"])
        except (ValueError, TypeError):
            continue
        snapshot.append(
            {
                "chunk_id": row["chunk_id"],
                "version_id": row["version_id"],
                "document_id": row["document_id"],
                "title": row["title"],
                "location_label": row["location_label"],
                "text": row["text"],
                "vector": vector,
                "dimension": row["dimension"],
            }
        )
    return revision, snapshot


def revalidate_chunks(
    conn: sqlite3.Connection, revision: int, chunk_ids: list[str]
) -> dict[str, dict] | None:
    """Fresh eligibility check before an answer is released (PRD 7.3 step 7).

    Returns ``{chunk_id: {title, location_label, text}}`` only when the
    revision is unchanged and every chunk still belongs to its document's
    active ready version; otherwise ``None``.
    """
    if knowledge_revision(conn) != revision:
        return None
    result: dict[str, dict] = {}
    for chunk_id in chunk_ids:
        row = conn.execute(
            """
            SELECT c.text AS text, c.location_label AS location_label,
                   d.title AS title, d.active_version_id AS active_version_id,
                   v.id AS version_id, v.processing_state AS state, d.deleted_at AS deleted_at
            FROM chunks c
            JOIN document_versions v ON v.id = c.version_id
            JOIN documents d ON d.id = v.document_id
            WHERE c.id = ?
            """,
            (chunk_id,),
        ).fetchone()
        if (
            row is None
            or row["deleted_at"] is not None
            or row["active_version_id"] != row["version_id"]
            or row["state"] != "ready"
        ):
            return None
        result[chunk_id] = {
            "title": row["title"],
            "location_label": row["location_label"],
            "text": row["text"],
        }
    return result


def eligible_chunk(conn: sqlite3.Connection, chunk_id: str) -> dict | None:
    """Current title/location/excerpt for the citation endpoint, or None."""
    row = conn.execute(
        """
        SELECT c.text AS text, c.location_label AS location_label, d.title AS title,
               d.active_version_id AS active_version_id, v.id AS version_id,
               v.processing_state AS state, d.deleted_at AS deleted_at
        FROM chunks c
        JOIN document_versions v ON v.id = c.version_id
        JOIN documents d ON d.id = v.document_id
        WHERE c.id = ?
        """,
        (chunk_id,),
    ).fetchone()
    if (
        row is None
        or row["deleted_at"] is not None
        or row["active_version_id"] != row["version_id"]
        or row["state"] != "ready"
    ):
        return None
    return {
        "title": row["title"],
        "location": row["location_label"],
        "excerpt": row["text"],
    }
