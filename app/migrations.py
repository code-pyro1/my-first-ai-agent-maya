"""Ordered schema migrations.

Migration numbering is tracked with SQLite's ``PRAGMA user_version`` and
mirrored into ``app_state.schema_version``. A restart never recreates tables.
No transaction is held open while waiting on a parser or a model.
"""

from __future__ import annotations

MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "initial enquiry and session schema",
        [
            """
            CREATE TABLE app_state (
                id                  INTEGER PRIMARY KEY CHECK (id = 1),
                schema_version      INTEGER NOT NULL,
                knowledge_revision  INTEGER NOT NULL DEFAULT 0,
                embedding_fingerprint TEXT,
                instance_epoch      TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                updated_at          TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE administrators (
                id                  TEXT PRIMARY KEY,
                username            TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash       TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                credentials_version INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE admin_sessions (
                token_hash          TEXT PRIMARY KEY,
                administrator_id    TEXT NOT NULL REFERENCES administrators(id) ON DELETE CASCADE,
                csrf_token_hash     TEXT NOT NULL,
                created_at          TEXT NOT NULL,
                last_seen_at        TEXT NOT NULL,
                absolute_expires_at TEXT NOT NULL,
                credentials_version INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE visitor_sessions (
                id              TEXT PRIMARY KEY,
                token_hash      TEXT NOT NULL UNIQUE,
                csrf_token_hash TEXT NOT NULL,
                created_at      TEXT NOT NULL,
                expires_at      TEXT NOT NULL,
                instance_epoch  TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE enquiries (
                id             TEXT PRIMARY KEY,
                name           TEXT NOT NULL,
                email          TEXT NOT NULL,
                enquiry        TEXT NOT NULL,
                status         TEXT NOT NULL CHECK (status IN ('new', 'in_progress', 'handled')),
                row_version    INTEGER NOT NULL DEFAULT 1,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL,
                expires_at     TEXT NOT NULL,
                notice_version TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE enquiry_submissions (
                visitor_session_id TEXT NOT NULL,
                idempotency_key    TEXT NOT NULL,
                payload_hmac       TEXT NOT NULL,
                enquiry_id         TEXT NOT NULL,
                saved_at           TEXT NOT NULL,
                state              TEXT NOT NULL CHECK (state IN ('saved', 'unavailable')),
                expires_at         TEXT NOT NULL,
                PRIMARY KEY (visitor_session_id, idempotency_key)
            )
            """,
            "CREATE INDEX idx_enquiries_status_created ON enquiries (status, created_at DESC)",
            "CREATE INDEX idx_enquiries_expires ON enquiries (expires_at)",
            "CREATE INDEX idx_enquiries_created ON enquiries (created_at DESC)",
            "CREATE INDEX idx_submissions_saved ON enquiry_submissions (visitor_session_id, saved_at)",
            "CREATE INDEX idx_visitor_expires ON visitor_sessions (expires_at)",
            "CREATE INDEX idx_admin_expires ON admin_sessions (absolute_expires_at)",
        ],
    ),
    (
        2,
        "knowledge documents, versions and chunks",
        [
            """
            CREATE TABLE documents (
                id                TEXT PRIMARY KEY,
                title             TEXT NOT NULL,
                active_version_id  TEXT,
                pending_version_id TEXT,
                review_version_id  TEXT,
                row_version       INTEGER NOT NULL DEFAULT 1,
                created_at        TEXT NOT NULL,
                updated_at        TEXT NOT NULL,
                deleted_at        TEXT,
                cleanup_state     TEXT NOT NULL DEFAULT 'complete'
                                  CHECK (cleanup_state IN ('complete', 'pending', 'failed'))
            )
            """,
            """
            CREATE TABLE document_versions (
                id                        TEXT PRIMARY KEY,
                document_id               TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                version_number            INTEGER NOT NULL,
                original_filename         TEXT,
                media_type                TEXT NOT NULL,
                source_hash               TEXT NOT NULL,
                private_storage_key       TEXT,
                byte_size                 INTEGER NOT NULL,
                processing_state          TEXT NOT NULL
                    CHECK (processing_state IN ('queued', 'extracting', 'embedding', 'ready', 'failed', 'revoked', 'purged')),
                job_token                 TEXT NOT NULL,
                error_code                TEXT,
                error_message             TEXT,
                extracted_character_count INTEGER NOT NULL DEFAULT 0,
                total_chunks              INTEGER NOT NULL DEFAULT 0,
                completed_chunks          INTEGER NOT NULL DEFAULT 0,
                embedding_fingerprint     TEXT,
                warnings_json             TEXT,
                created_at                TEXT NOT NULL,
                published_at              TEXT,
                revoked_at                TEXT,
                purged_at                 TEXT,
                UNIQUE (document_id, version_number)
            )
            """,
            """
            CREATE TABLE chunks (
                id                   TEXT PRIMARY KEY,
                version_id           TEXT NOT NULL REFERENCES document_versions(id) ON DELETE CASCADE,
                ordinal              INTEGER NOT NULL,
                text                 TEXT NOT NULL,
                location_kind        TEXT NOT NULL,
                location_label       TEXT NOT NULL,
                embedding_json       TEXT,
                embedding_dimension  INTEGER,
                embedding_fingerprint TEXT,
                UNIQUE (version_id, ordinal)
            )
            """,
            "CREATE INDEX idx_documents_deleted ON documents (deleted_at)",
            "CREATE INDEX idx_versions_document ON document_versions (document_id, version_number)",
            "CREATE INDEX idx_versions_state ON document_versions (processing_state)",
            "CREATE INDEX idx_versions_hash ON document_versions (source_hash)",
            "CREATE INDEX idx_chunks_version ON chunks (version_id, ordinal)",
        ],
    ),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]
