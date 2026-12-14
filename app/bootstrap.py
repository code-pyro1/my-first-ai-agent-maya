"""Idempotent local bootstrap and readiness checks.

``bootstrap`` may run any number of times: it creates the private data
directory, the application secret, the database schema and the singleton
``app_state`` row exactly once, and never deletes user data.
"""

from __future__ import annotations

import shutil
import sqlite3
import uuid
from dataclasses import dataclass

from . import clock
from .config import Settings, create_secret, ensure_data_dir, load_secret
from .database import connect, current_version, migrate, transaction
from .migrations import SCHEMA_VERSION


@dataclass
class BootstrapReport:
    data_dir: str
    schema_version: int
    secret_created: bool
    state_created: bool


def bootstrap(settings: Settings) -> BootstrapReport:
    ensure_data_dir(settings)
    secret_existed = settings.secret_path.exists()
    create_secret(settings)
    conn = connect(settings)
    try:
        migrate(conn)
        state_created = False
        with transaction(conn):
            row = conn.execute("SELECT id FROM app_state WHERE id = 1").fetchone()
            if row is None:
                now = clock.iso_now()
                conn.execute(
                    """
                    INSERT INTO app_state
                        (id, schema_version, knowledge_revision, embedding_fingerprint,
                         instance_epoch, created_at, updated_at)
                    VALUES (1, ?, 0, NULL, ?, ?, ?)
                    """,
                    (SCHEMA_VERSION, str(uuid.uuid4()), now, now),
                )
                state_created = True
            else:
                conn.execute(
                    "UPDATE app_state SET schema_version = ?, updated_at = ? WHERE id = 1",
                    (SCHEMA_VERSION, clock.iso_now()),
                )
        version = current_version(conn)
    finally:
        conn.close()
    return BootstrapReport(
        data_dir=str(settings.data_dir),
        schema_version=version,
        secret_created=not secret_existed,
        state_created=state_created,
    )


def ollama_status(settings: Settings) -> dict:
    """Report local model readiness without leaking prompts or data.

    Slice B1 does not use the models yet; the probe is deliberately honest
    about that instead of showing a green 'AI ready' light.
    """
    import json
    import urllib.error
    import urllib.request

    result: dict = {
        "base_url": settings.ollama_base_url,
        "generation_model": settings.generation_model,
        "embedding_model": settings.embedding_model,
        "reachable": False,
        "generation_present": False,
        "embedding_present": False,
        "detail": "",
        "used_by_this_slice": False,
    }
    try:
        request = urllib.request.Request(f"{settings.ollama_base_url}/api/tags", method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))
        result["reachable"] = True
        names = {model.get("name", "") for model in payload.get("models", [])}
        result["generation_present"] = settings.generation_model in names
        result["embedding_present"] = settings.embedding_model in names
        missing = [
            name
            for name, present in (
                (settings.generation_model, result["generation_present"]),
                (settings.embedding_model, result["embedding_present"]),
            )
            if not present
        ]
        result["detail"] = "models missing: " + ", ".join(missing) if missing else "models present"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        result["detail"] = f"unavailable: {exc.__class__.__name__}"
    return result


def storage_status(settings: Settings) -> dict:
    info: dict = {"data_dir": str(settings.data_dir), "writable": False, "database": "missing"}
    try:
        probe = settings.data_dir / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        info["writable"] = True
    except OSError:
        pass
    if settings.database_path.exists():
        try:
            conn = connect(settings)
            try:
                version = current_version(conn)
                count = conn.execute("SELECT COUNT(*) AS n FROM administrators").fetchone()["n"]
            finally:
                conn.close()
            info["database"] = f"schema {version}, {count} administrator(s)"
        except sqlite3.Error as exc:
            info["database"] = f"unavailable: {exc.__class__.__name__}"
    free = shutil.disk_usage(settings.data_dir).free if settings.data_dir.exists() else 0
    info["free_bytes"] = free
    return info
