"""F04 field contract and request hardening (PRD sections 6, 11.1, 12)."""

from __future__ import annotations

import json

from conftest import ORIGIN, enquiry_payload, submit


def _field_errors(response) -> dict:
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    return body["error"].get("field_errors", {})


def test_unicode_name_with_apostrophe_and_hyphen_is_accepted(client, visitor_csrf):
    response = submit(client, visitor_csrf, name="  José O'Brien-Łukasz  ")
    assert response.status_code == 201, response.text


def test_blank_name_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, name="   ")
    assert "name" in _field_errors(response)


def test_name_over_100_characters_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, name="A" * 101)
    assert "name" in _field_errors(response)


def test_invalid_email_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, email="not-an-email")
    assert "email" in _field_errors(response)


def test_email_over_254_characters_is_rejected(client, visitor_csrf):
    local = "a" * 250
    response = submit(client, visitor_csrf, email=f"{local}@example.com")
    assert "email" in _field_errors(response)


def test_blank_enquiry_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, enquiry="   \n  ")
    assert "enquiry" in _field_errors(response)


def test_enquiry_over_5000_characters_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, enquiry="x" * 5001)
    assert "enquiry" in _field_errors(response)


def test_acknowledgement_is_required(client, visitor_csrf):
    response = submit(client, visitor_csrf, acknowledged_notice=False)
    assert "acknowledged_notice" in _field_errors(response)


def test_invalid_idempotency_key_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, idempotency_key="not-a-uuid")
    assert "idempotency_key" in _field_errors(response)


def test_extra_contact_field_is_rejected(client, visitor_csrf):
    response = submit(client, visitor_csrf, phone="+44 7700 900000")
    errors = _field_errors(response)
    assert "phone" in errors


def test_body_is_stored_trimmed_of_surrounding_whitespace(client, admin_csrf):
    session = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    visitor_csrf = session.json()["csrf_token"]
    created = submit(
        client,
        visitor_csrf,
        name="  Padded Name  ",
        enquiry="  Line one.\n\nLine two.  ",
    )
    assert created.status_code == 201, created.text
    reference = created.json()["reference"]
    detail = client.get(f"/api/admin/enquiries/{reference}")
    assert detail.status_code == 200, detail.text
    enquiry = detail.json()["enquiry"]
    assert enquiry["name"] == "Padded Name"
    assert enquiry["enquiry"] == "Line one.\n\nLine two."


def test_submission_requires_json_content_type(client, visitor_csrf):
    payload = enquiry_payload()
    response = client.post(
        "/api/enquiries",
        content=json.dumps(payload),
        headers={"Origin": ORIGIN, "X-CSRF-Token": visitor_csrf, "Content-Type": "text/plain"},
    )
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"


def test_submission_requires_matching_csrf(client, visitor_csrf):
    response = client.post(
        "/api/enquiries",
        json=enquiry_payload(),
        headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong-token"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "REQUEST_NOT_ALLOWED"


def test_submission_requires_an_origin(client, visitor_csrf):
    response = client.post(
        "/api/enquiries",
        json=enquiry_payload(),
        headers={"X-CSRF-Token": visitor_csrf},
    )
    assert response.status_code == 403


def test_submission_requires_a_visitor_session(client):
    response = client.post(
        "/api/enquiries",
        json=enquiry_payload(),
        headers={"Origin": ORIGIN, "X-CSRF-Token": "anything"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_REQUIRED"
