"""F05 inbox: list, detail, status transitions, stale versions, deletion."""

from __future__ import annotations

import uuid

from conftest import ORIGIN, admin_headers, login_admin, submit


def _create_enquiry(client, csrf, **overrides) -> str:
    response = submit(client, csrf, **overrides)
    assert response.status_code == 201, response.text
    return response.json()["reference"]


def _open_visitor(client) -> str:
    response = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    assert response.status_code in {200, 201}, response.text
    return response.json()["csrf_token"]


def test_inbox_lists_and_counts_unexpired_enquiries(client):
    visitor_csrf = _open_visitor(client)
    reference = _create_enquiry(client, visitor_csrf, name="Iris Example")
    admin_csrf = login_admin(client)

    listing = client.get("/api/admin/enquiries")
    assert listing.status_code == 200, listing.text
    payload = listing.json()
    assert payload["counts"]["all"] == 1
    assert payload["counts"]["new"] == 1
    assert payload["items"][0]["id"] == reference
    assert payload["items"][0]["name"] == "Iris Example"
    assert len(payload["items"][0]["preview"]) <= 120

    detail = client.get(f"/api/admin/enquiries/{reference}")
    assert detail.status_code == 200
    assert detail.json()["enquiry"]["email"] == "visitor@example.com"


def test_list_status_filter_and_invalid_filter(client):
    visitor_csrf = _open_visitor(client)
    _create_enquiry(client, visitor_csrf, enquiry="First question?")
    login_admin(client)

    filtered = client.get("/api/admin/enquiries", params={"status": "new"})
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1

    bad = client.get("/api/admin/enquiries", params={"status": "archived"})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "VALIDATION_ERROR"


def test_status_transitions_and_stale_version(client):
    visitor_csrf = _open_visitor(client)
    reference = _create_enquiry(client, visitor_csrf)
    admin_csrf = login_admin(client)

    to_progress = client.patch(
        f"/api/admin/enquiries/{reference}",
        json={"status": "in_progress", "expected_row_version": 1},
        headers=admin_headers(admin_csrf),
    )
    assert to_progress.status_code == 200, to_progress.text
    assert to_progress.json()["enquiry"]["status"] == "in_progress"
    assert to_progress.json()["enquiry"]["row_version"] == 2

    # Stale edit using the old version is refused.
    stale = client.patch(
        f"/api/admin/enquiries/{reference}",
        json={"status": "handled", "expected_row_version": 1},
        headers=admin_headers(admin_csrf),
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "STALE_RECORD"

    to_handled = client.patch(
        f"/api/admin/enquiries/{reference}",
        json={"status": "handled", "expected_row_version": 2},
        headers=admin_headers(admin_csrf),
    )
    assert to_handled.status_code == 200
    assert to_handled.json()["enquiry"]["status"] == "handled"

    # handled -> in_progress is allowed.
    reopen = client.patch(
        f"/api/admin/enquiries/{reference}",
        json={"status": "in_progress", "expected_row_version": 3},
        headers=admin_headers(admin_csrf),
    )
    assert reopen.status_code == 200


def test_invalid_transition_is_refused(client):
    visitor_csrf = _open_visitor(client)
    reference = _create_enquiry(client, visitor_csrf)
    admin_csrf = login_admin(client)

    # new -> new is not a transition.
    response = client.patch(
        f"/api/admin/enquiries/{reference}",
        json={"status": "new", "expected_row_version": 1},
        headers=admin_headers(admin_csrf),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"


def test_delete_removes_detail_and_blocks_retry(client):
    session = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    visitor_csrf = session.json()["csrf_token"]
    key = str(uuid.uuid4())
    created = submit(client, visitor_csrf, idempotency_key=key)
    assert created.status_code == 201, created.text
    reference = created.json()["reference"]

    admin_csrf = login_admin(client)
    deleted = client.delete(
        f"/api/admin/enquiries/{reference}",
        params={"expected_row_version": 1},
        headers=admin_headers(admin_csrf),
    )
    assert deleted.status_code == 204, deleted.text

    missing = client.get(f"/api/admin/enquiries/{reference}")
    assert missing.status_code == 404

    # Retrying the original key can no longer resurrect deleted PII.
    retry = submit(client, visitor_csrf, idempotency_key=key)
    assert retry.status_code == 410
    assert retry.json()["error"]["code"] == "SUBMISSION_UNAVAILABLE"


def test_delete_with_stale_version_is_refused(client):
    visitor_csrf = _open_visitor(client)
    reference = _create_enquiry(client, visitor_csrf)
    admin_csrf = login_admin(client)

    response = client.delete(
        f"/api/admin/enquiries/{reference}",
        params={"expected_row_version": 99},
        headers=admin_headers(admin_csrf),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STALE_RECORD"


def test_admin_can_be_logged_out(client):
    admin_csrf = login_admin(client)
    logout = client.post("/api/admin/logout", headers=admin_headers(admin_csrf))
    assert logout.status_code == 204, logout.text
    after = client.get("/api/admin/session")
    assert after.status_code == 401
