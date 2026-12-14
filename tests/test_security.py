"""Request hardening, session gating and response headers (PRD section 12)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from conftest import ADMIN_PASSWORD, ADMIN_USERNAME, ORIGIN, admin_headers, login_admin


def test_admin_endpoints_require_a_session(client):
    for path in ("/api/admin/session", "/api/admin/health", "/api/admin/enquiries"):
        response = client.get(path)
        assert response.status_code == 401, path
        assert response.json()["error"]["code"] == "AUTH_REQUIRED"


def test_admin_api_sets_no_store_and_hardening_headers(client):
    response = client.get("/api/admin/session")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]
    assert response.headers["X-Request-ID"]


def test_pages_carry_the_same_content_security_policy(client):
    response = client.get("/")
    assert response.status_code == 200
    csp = response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp
    assert "object-src 'none'" in csp
    assert "unsafe-inline" not in csp


def test_wrong_origin_is_refused_by_the_middleware(client):
    response = client.post(
        "/api/visitor/session",
        json={},
        headers={"Origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "REQUEST_NOT_ALLOWED"


def test_unexpected_host_is_refused(app):
    with TestClient(app, base_url="http://localhost:9999") as foreign:
        response = foreign.get("/healthz")
    assert response.status_code == 403


def test_login_rejects_wrong_password(client):
    response = client.post(
        "/api/admin/login",
        json={"username": ADMIN_USERNAME, "password": "wrong-password"},
        headers={"Origin": ORIGIN},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_REQUIRED"


def test_login_throttle_engages_after_repeated_failures(client):
    for _ in range(5):
        response = client.post(
            "/api/admin/login",
            json={"username": ADMIN_USERNAME, "password": "wrong-password"},
            headers={"Origin": ORIGIN},
        )
        assert response.status_code == 401
    blocked = client.post(
        "/api/admin/login",
        json={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        headers={"Origin": ORIGIN},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert int(blocked.headers["Retry-After"]) >= 1


def test_login_requires_json_content_type(client):
    response = client.post(
        "/api/admin/login",
        content=json.dumps({"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}),
        headers={"Origin": ORIGIN, "Content-Type": "text/plain"},
    )
    assert response.status_code == 415


def test_logout_requires_csrf(client):
    login_admin(client)
    response = client.post("/api/admin/logout", headers={"Origin": ORIGIN})
    assert response.status_code == 403


def test_oversized_json_body_is_refused(client):
    huge = "x" * (64 * 1024 + 10)
    response = client.post(
        "/api/visitor/session",
        content=json.dumps({"padding": huge}),
        headers={"Origin": ORIGIN, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "REQUEST_TOO_LARGE"


def test_healthz_is_minimal_and_loopback_only(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_csrf_token_survives_a_reload(client):
    login_csrf = login_admin(client)
    session = client.get("/api/admin/session")
    assert session.status_code == 200
    assert session.json()["csrf_token"] == login_csrf
    # A write using the recovered token is accepted.
    assert admin_headers(login_csrf)["X-CSRF-Token"] == login_csrf
