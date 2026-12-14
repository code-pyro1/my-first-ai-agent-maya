"""F04 submission: idempotency, conflict, unavailability and rate limiting.

These tests talk to the real FastAPI application through ``TestClient``. The
settings point ``OLLAMA_BASE_URL`` at a closed port, so a passing enquiry proves
the save path never depends on the model service (PRD section 6, F04).
"""

from __future__ import annotations

import uuid

import pytest

from conftest import ORIGIN, submit

from app.services import enquiries


def test_submission_saves_and_returns_receipt(client, visitor_csrf):
    response = submit(client, visitor_csrf)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "new"
    assert body["retention_days"] == 30
    assert body["saved_at"].endswith("Z")
    uuid.UUID(body["reference"])  # a stable opaque reference


def test_duplicate_same_key_returns_the_same_reference(client, visitor_csrf):
    key = str(uuid.uuid4())
    first = submit(client, visitor_csrf, idempotency_key=key)
    assert first.status_code == 201, first.text
    second = submit(client, visitor_csrf, idempotency_key=key)
    assert second.status_code == 200, second.text
    assert second.json()["reference"] == first.json()["reference"]
    assert second.json()["saved_at"] == first.json()["saved_at"]


def test_same_key_different_details_is_a_conflict(client, visitor_csrf):
    key = str(uuid.uuid4())
    assert submit(client, visitor_csrf, idempotency_key=key).status_code == 201
    response = submit(client, visitor_csrf, idempotency_key=key, enquiry="A different question entirely.")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "SUBMISSION_CONFLICT"


def test_rate_limit_allows_five_then_rejects_a_sixth(client, visitor_csrf):
    for index in range(5):
        response = submit(client, visitor_csrf, enquiry=f"Question number {index}?")
        assert response.status_code == 201, response.text
    sixth = submit(client, visitor_csrf, enquiry="One question too many?")
    assert sixth.status_code == 429
    assert sixth.json()["error"]["code"] == "RATE_LIMITED"
    assert sixth.json()["error"]["retryable"] is True
    assert int(sixth.headers["Retry-After"]) >= 1


def test_matching_retry_does_not_consume_quota_at_the_limit(client, visitor_csrf):
    key = str(uuid.uuid4())
    first = submit(client, visitor_csrf, idempotency_key=key)
    assert first.status_code == 201
    for index in range(4):
        assert submit(client, visitor_csrf, enquiry=f"Filler {index}?").status_code == 201
    # The quota is now full, but a matching retry is resolved before the limit.
    retry = submit(client, visitor_csrf, idempotency_key=key)
    assert retry.status_code == 200, retry.text
    assert retry.json()["reference"] == first.json()["reference"]


def test_tombstones_still_count_towards_the_rate_limit(service_state):
    """A deleted submission was still a submission for quota purposes."""

    conn = service_state["conn"]
    secret = service_state["secret"]
    visitor_id = str(uuid.uuid4())
    visitor_expires = service_state["far_future"]

    results = []
    for index in range(5):
        payload = enquiries.EnquiryCreate(
            name="Quota Visitor",
            email="quota@example.com",
            enquiry=f"Quota question {index}?",
            acknowledged_notice=True,
            idempotency_key=str(uuid.uuid4()),
        )
        results.append(
            enquiries.create_enquiry(
                conn,
                secret=secret,
                visitor_session_id=visitor_id,
                visitor_expires_at=visitor_expires,
                payload=payload,
                retention_days=30,
            )
        )

    # Simulate an administrator deleting one record: a tombstone remains.
    enquiries.delete_enquiry(conn, results[0].enquiry_id, expected_row_version=1)

    sixth = enquiries.EnquiryCreate(
        name="Quota Visitor",
        email="quota@example.com",
        enquiry="Still rate limited?",
        acknowledged_notice=True,
        idempotency_key=str(uuid.uuid4()),
    )
    with pytest.raises(enquiries.ApiError) as excinfo:
        enquiries.create_enquiry(
            conn,
            secret=secret,
            visitor_session_id=visitor_id,
            visitor_expires_at=visitor_expires,
            payload=sixth,
            retention_days=30,
        )
    assert excinfo.value.status_code == 429
    assert excinfo.value.code == "RATE_LIMITED"


def test_visitor_session_can_be_reused(client):
    first = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    assert first.status_code == 201
    second = client.post("/api/visitor/session", json={}, headers={"Origin": ORIGIN})
    assert second.status_code == 200
    assert second.json()["csrf_token"] == first.json()["csrf_token"]
