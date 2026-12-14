"""Shared pytest fixtures.

Each test gets an isolated private data directory, a frozen clock and its own
application instance. Nothing touches the developer's real ``data/`` folder.
"""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import clock
from app.auth import hash_password
from app.bootstrap import bootstrap
from app.config import Settings, load_secret
from app.database import connect, transaction
from app.main import create_app

ORIGIN = "http://127.0.0.1:8000"
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def frozen_clock(monkeypatch):
    """Freeze ``app.clock.now`` and expose a movable holder."""
    holder = {"now": datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(clock, "now", lambda: holder["now"])
    return holder


@pytest.fixture
def settings(tmp_path, frozen_clock):
    return Settings(
        mode="demo",
        host="127.0.0.1",
        port=8000,
        origin=ORIGIN,
        data_dir=tmp_path / "data",
        # Deliberately closed port: proves the enquiry path never needs Ollama.
        ollama_base_url="http://127.0.0.1:9",
        generation_model="qwen3:1.7b",
        embedding_model="nomic-embed-text:v1.5",
        enquiry_retention_days=30,
        generation_timeout_seconds=120,
        langsmith_tracing=False,
    )


@pytest.fixture
def app(settings):
    bootstrap(settings)
    conn = connect(settings)
    try:
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO administrators
                    (id, username, password_hash, created_at, credentials_version)
                VALUES (?, ?, ?, ?, 1)
                """,
                ("admin-1", ADMIN_USERNAME, hash_password(ADMIN_PASSWORD), clock.iso_now()),
            )
    finally:
        conn.close()
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app, base_url=ORIGIN) as test_client:
        yield test_client


def open_visitor(client: TestClient) -> str:
    response = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    assert response.status_code == 201, response.text
    return response.json()["csrf_token"]


def enquiry_payload(**overrides) -> dict:
    payload = {
        "name": "Test Visitor",
        "email": "visitor@example.com",
        "enquiry": "Could you tell me about the Website Starter package?",
        "acknowledged_notice": True,
        "idempotency_key": str(uuid.uuid4()),
    }
    payload.update(overrides)
    return payload


def submit(client: TestClient, csrf: str, **overrides):
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
    return client.post("/api/enquiries", json=enquiry_payload(**overrides), headers=headers)


def login_admin(client: TestClient) -> str:
    response = client.post(
        "/api/admin/login",
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 200, response.text
    return response.json()["csrf_token"]


@pytest.fixture
def service_state(app, settings, frozen_clock):
    """A direct connection plus callable clock for service-level tests."""
    conn = connect(settings)
    try:
        yield {
            "conn": conn,
            "settings": settings,
            "secret": load_secret(settings),
            "clock": frozen_clock,
            "far_future": clock.to_iso(frozen_clock["now"] + timedelta(days=400)),
        }
    finally:
        conn.close()


@pytest.fixture
def visitor_csrf(client) -> str:
    return open_visitor(client)


@pytest.fixture
def admin_csrf(client) -> str:
    return login_admin(client)


def admin_headers(csrf: str) -> dict:
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def all_enquiry_rows(settings):
    conn = connect(settings)
    try:
        return conn.execute("SELECT * FROM enquiries ORDER BY created_at").fetchall()
    finally:
        conn.close()
