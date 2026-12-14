"""Durable ingestion worker: extraction, chunking, embedding (F01).

One bounded worker thread processes queued document versions serially. It
never holds a database transaction while parsing or waiting on the model, and
it re-checks the job token before every write so a discarded, deleted or
retried version can never be resurrected by a late worker (F02-R06).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .. import clock
from ..adapters.document_parsers import extract
from ..adapters.local_models import (
    EMBEDDING_FORMAT_VERSION,
    ModelMissing,
    ModelOutputInvalid,
    ModelTimeout,
    ModelUnavailable,
    compose_fingerprint,
    run_with_deadline,
)
from ..config import Settings
from ..database import connect, transaction
from ..errors import (
    DOCUMENT_LIMIT_EXCEEDED,
    EMBEDDING_INCOMPATIBLE,
    MODEL_MISSING,
    MODEL_UNAVAILABLE,
    ApiError,
)
from .knowledge import MAX_RETAINED_CHARS, MAX_RETAINED_CHUNKS, storage_path

logger = logging.getLogger("studioguide.ingestion")

CHUNK_SIZE = 800
CHUNK_OVERLAP = 120
EMBEDDING_BATCH = 8
POLL_SECONDS = 0.5


def recover_interrupted(conn: sqlite3.Connection) -> int:
    """Restart converts in-flight jobs into a recoverable failed state (F00-R04)."""
    with transaction(conn):
        cursor = conn.execute(
            """
            UPDATE document_versions
            SET processing_state = 'failed', error_code = 'INTERRUPTED',
                error_message = 'Processing was interrupted when the app stopped. Retry this version.'
            WHERE processing_state IN ('extracting', 'embedding')
            """
        )
        return cursor.rowcount


# ---------------------------------------------------------------------- chunking
def build_chunks(segments) -> list[dict]:
    """Split extracted segments into locatable chunks (PRD section 8.4)."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE,
        chunk_overlap=CHUNK_OVERLAP,
        separators=["\n\n", "\n", ". ", " ", ""],
        keep_separator=True,
    )
    chunks: list[dict] = []
    for segment in segments:
        for piece in splitter.split_text(segment.text):
            text = piece.strip()
            if not text:
                continue
            chunks.append(
                {
                    "text": text,
                    "location_kind": segment.location_kind,
                    "location_label": segment.location_label,
                }
            )
    return chunks


class _JobLost(Exception):
    """The job token no longer matches; a newer state owns this version."""


def _guard(conn: sqlite3.Connection, version_id: str, job_token: str) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT v.id, v.processing_state, v.job_token, d.deleted_at
        FROM document_versions v JOIN documents d ON d.id = v.document_id
        WHERE v.id = ?
        """,
        (version_id,),
    ).fetchone()
    if (
        row is None
        or row["job_token"] != job_token
        or row["deleted_at"] is not None
        or row["processing_state"] in ("revoked", "purged", "ready", "failed")
    ):
        raise _JobLost(version_id)
    return row


def _fail_version(
    conn: sqlite3.Connection,
    version_id: str,
    job_token: str,
    *,
    code: str,
    message: str,
) -> None:
    try:
        _guard(conn, version_id, job_token)
    except _JobLost:
        return
    with transaction(conn):
        try:
            _guard(conn, version_id, job_token)
        except _JobLost:
            return
        conn.execute(
            """
            UPDATE document_versions SET processing_state = 'failed',
                error_code = ?, error_message = ? WHERE id = ? AND job_token = ?
            """,
            (code, message, version_id, job_token),
        )


def _corpus_totals(conn: sqlite3.Connection, exclude_version_id: str) -> tuple[int, int]:
    row = conn.execute(
        """
        SELECT
          (SELECT COALESCE(SUM(extracted_character_count), 0) FROM document_versions
             WHERE id != ? AND processing_state IN ('queued','extracting','embedding','ready','failed')) AS chars,
          (SELECT COUNT(*) FROM chunks c JOIN document_versions v ON v.id = c.version_id
             WHERE v.id != ? AND v.processing_state IN ('queued','extracting','embedding','ready','failed')) AS chunks
        """,
        (exclude_version_id, exclude_version_id),
    ).fetchone()
    return int(row["chars"]), int(row["chunks"])


def process_version(
    settings: Settings, gateway, conn: sqlite3.Connection, version_row: sqlite3.Row
) -> None:
    """Process one claimed version end to end (already marked extracting)."""
    version_id = version_row["id"]
    job_token = version_row["job_token"]
    document_id = version_row["document_id"]
    key = version_row["private_storage_key"]
    extension = Path(version_row["original_filename"] or "").suffix.lower()
    if not extension or not key:
        _fail_version(
            conn, version_id, job_token,
            code="EXTRACTION_FAILED",
            message="The stored upload could not be located.",
        )
        return
    path = storage_path(settings, key)
    if not path.exists():
        _fail_version(
            conn, version_id, job_token,
            code="EXTRACTION_FAILED",
            message="The stored upload file is missing. Upload the document again.",
        )
        return

    try:
        extracted = extract(path, extension)
    except ApiError as exc:
        _fail_version(conn, version_id, job_token, code=exc.code, message=exc.message)
        return
    except Exception:  # parser surprises must fail the draft, never the worker
        logger.warning("extraction crashed version=%s", version_id, exc_info=True)
        _fail_version(
            conn, version_id, job_token,
            code="EXTRACTION_FAILED",
            message="This file could not be read. It may be corrupt or in an unsupported variant.",
        )
        return

    try:
        chunks = build_chunks(extracted.segments)
    except Exception:  # a splitter failure must fail the draft, never strand it
        logger.warning("chunking crashed version=%s", version_id, exc_info=True)
        _fail_version(
            conn, version_id, job_token,
            code="EXTRACTION_FAILED",
            message="This file could not be read. It may be corrupt or in an unsupported variant.",
        )
        return
    if not chunks:
        _fail_version(
            conn, version_id, job_token,
            code="EXTRACTION_FAILED",
            message="This file contains no readable text to publish.",
        )
        return

    try:
        retained_chars, retained_chunks = _corpus_totals(conn, version_id)
    except sqlite3.Error:
        retained_chars, retained_chunks = 0, 0
    if retained_chars + extracted.character_count > MAX_RETAINED_CHARS:
        _fail_version(
            conn, version_id, job_token,
            code=DOCUMENT_LIMIT_EXCEEDED,
            message=(
                f"The retained corpus would exceed {MAX_RETAINED_CHARS:,} characters. "
                "Delete unused documents or upload a shorter file."
            ),
        )
        return
    if retained_chunks + len(chunks) > MAX_RETAINED_CHUNKS:
        _fail_version(
            conn, version_id, job_token,
            code=DOCUMENT_LIMIT_EXCEEDED,
            message=(
                f"The retained corpus would exceed {MAX_RETAINED_CHUNKS:,} stored passages. "
                "Delete unused documents or upload a shorter file."
            ),
        )
        return

    # Persist chunk texts and counts, then embed in bounded batches.
    try:
        with transaction(conn):
            _guard(conn, version_id, job_token)
            conn.execute("DELETE FROM chunks WHERE version_id = ?", (version_id,))
            for ordinal, chunk in enumerate(chunks):
                conn.execute(
                    """
                    INSERT INTO chunks (id, version_id, ordinal, text, location_kind, location_label)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        version_id,
                        ordinal,
                        chunk["text"],
                        chunk["location_kind"],
                        chunk["location_label"],
                    ),
                )
            conn.execute(
                """
                UPDATE document_versions SET processing_state = 'embedding',
                    extracted_character_count = ?, total_chunks = ?, completed_chunks = 0,
                    warnings_json = ?
                WHERE id = ? AND job_token = ?
                """,
                (
                    extracted.character_count,
                    len(chunks),
                    json.dumps(extracted.warnings),
                    version_id,
                    job_token,
                ),
            )
    except _JobLost:
        return

    fingerprint: str | None = None
    dimension: int | None = None
    try:
        for start in range(0, len(chunks), EMBEDDING_BATCH):
            batch = chunks[start : start + EMBEDDING_BATCH]
            batch_texts = [chunk["text"] for chunk in batch]
            # Bounded wait: a hung model call fails the draft (retryable)
            # instead of holding the version in "embedding" forever. The
            # job-token guard below stops any late thread writing results.
            vectors = run_with_deadline(
                lambda: gateway.embed_documents(batch_texts), 180
            )
            if len(vectors) != len(batch):
                raise ModelOutputInvalid("The embedding model returned the wrong number of vectors.")
            batch_dimension = len(vectors[0])
            # Mixed dimensions are never stored (PRD 8.4).
            if dimension is None:
                dimension = batch_dimension
            elif batch_dimension != dimension:
                raise ModelOutputInvalid("The embedding model changed vector size mid-document.")
            if fingerprint is None:
                fingerprint = _resolve_fingerprint(conn, settings, gateway, dimension)
            with transaction(conn):
                _guard(conn, version_id, job_token)
                rows = conn.execute(
                    "SELECT id FROM chunks WHERE version_id = ? ORDER BY ordinal ASC LIMIT ? OFFSET ?",
                    (version_id, EMBEDDING_BATCH, start),
                ).fetchall()
                for row, vector in zip(rows, vectors):
                    conn.execute(
                        """
                        UPDATE chunks SET embedding_json = ?, embedding_dimension = ?,
                            embedding_fingerprint = ? WHERE id = ?
                        """,
                        (
                            json.dumps([round(float(value), 6) for value in vector]),
                            batch_dimension,
                            fingerprint,
                            row["id"],
                        ),
                    )
                conn.execute(
                    """
                    UPDATE document_versions SET completed_chunks = ?, embedding_fingerprint = ?
                    WHERE id = ? AND job_token = ?
                    """,
                    (min(start + EMBEDDING_BATCH, len(chunks)), fingerprint, version_id, job_token),
                )
    except _JobLost:
        return
    except ModelMissing:
        _fail_version(
            conn, version_id, job_token,
            code=MODEL_MISSING,
            message="The embedding model is not installed. Install it with Ollama, then retry this version.",
        )
        return
    except (ModelUnavailable, ModelTimeout):
        _fail_version(
            conn, version_id, job_token,
            code=MODEL_UNAVAILABLE,
            message="The local embedding model is unavailable. Start Ollama, then retry this version.",
        )
        return
    except ModelOutputInvalid:
        _fail_version(
            conn, version_id, job_token,
            code=MODEL_UNAVAILABLE,
            message="The embedding model returned unusable vectors. Retry this version.",
        )
        return
    except ApiError as exc:
        _fail_version(conn, version_id, job_token, code=exc.code, message=exc.message)
        return
    except Exception:
        # Safety net (regression: an unclassified gateway/config error used
        # to escape here and strand the version in "embedding" forever).
        # Any unexpected failure now ends as a visible, retryable draft.
        logger.warning("embedding crashed version=%s", version_id, exc_info=True)
        _fail_version(
            conn, version_id, job_token,
            code=MODEL_UNAVAILABLE,
            message=(
                "The assistant's local brain (Ollama) could not learn from this "
                "file just now. Check that Ollama is running, then press Try again."
            ),
        )
        return

    try:
        with transaction(conn):
            _guard(conn, version_id, job_token)
            conn.execute(
                """
                UPDATE document_versions SET processing_state = 'ready',
                    error_code = NULL, error_message = NULL
                WHERE id = ? AND job_token = ?
                """,
                (version_id, job_token),
            )
    except _JobLost:
        return
    _ = document_id


def _resolve_fingerprint(
    conn: sqlite3.Connection, settings: Settings, gateway, dimension: int
) -> str:
    """Set the corpus fingerprint on first use; refuse mixed fingerprints."""
    configured = gateway.configured_fingerprint(dimension)
    with transaction(conn):
        row = conn.execute(
            "SELECT embedding_fingerprint FROM app_state WHERE id = 1"
        ).fetchone()
        stored = row[0] if row else None
        if stored is None:
            conn.execute(
                "UPDATE app_state SET embedding_fingerprint = ?, updated_at = ? WHERE id = 1",
                (configured, clock.iso_now()),
            )
            return configured
        if stored != configured:
            raise ApiError(
                503,
                EMBEDDING_INCOMPATIBLE,
                "Stored embeddings use a different embedding model. Run the local reindex step.",
                retryable=True,
            )
        return stored


def _claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    with transaction(conn):
        row = conn.execute(
            """
            SELECT * FROM document_versions
            WHERE processing_state = 'queued'
            ORDER BY created_at ASC, id ASC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        cursor = conn.execute(
            """
            UPDATE document_versions SET processing_state = 'extracting'
            WHERE id = ? AND job_token = ? AND processing_state = 'queued'
            """,
            (row["id"], row["job_token"]),
        )
        if cursor.rowcount != 1:
            return None
    return conn.execute(
        "SELECT * FROM document_versions WHERE id = ?", (row["id"],)
    ).fetchone()


def run_worker(settings: Settings, gateway, stop_event: threading.Event) -> None:
    """Serial polling loop; exits cleanly when ``stop_event`` is set."""
    while not stop_event.is_set():
        conn = connect(settings)
        try:
            claimed = _claim_next(conn)
        except sqlite3.Error:
            logger.warning("ingestion claim failed", exc_info=True)
            claimed = None
        finally:
            pass
        try:
            if claimed is None:
                stop_event.wait(POLL_SECONDS)
                continue
            process_version(settings, gateway, conn, claimed)
        except Exception:  # the worker must survive any single bad version
            logger.warning("ingestion job crashed version=%s", claimed["id"] if claimed else "?", exc_info=True)
        finally:
            conn.close()


def start_worker(settings: Settings, gateway) -> tuple[threading.Thread, threading.Event]:
    stop_event = threading.Event()
    thread = threading.Thread(
        target=run_worker,
        args=(settings, gateway, stop_event),
        name="studioguide-ingestion",
        daemon=True,
    )
    thread.start()
    return thread, stop_event


def stop_worker(thread: threading.Thread, stop_event: threading.Event) -> None:
    stop_event.set()
    thread.join(timeout=2)
