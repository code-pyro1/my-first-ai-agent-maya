"""Retention hiding, retry blocking and physical purge (PRD section 12.4).

Time-dependent behaviour is exercised through the service layer with a movable
clock, because an administrator session would legitimately time out long before
a 30-day retention window elapses.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from app import clock
from app.services import enquiries


def _payload(**overrides) -> enquiries.EnquiryCreate:
    values = {
        "name": "Retention Tester",
        "email": "retention@example.com",
        "enquiry": "A question that must expire eventually.",
        "acknowledged_notice": True,
        "idempotency_key": str(uuid.uuid4()),
    }
    values.update(overrides)
    return enquiries.EnquiryCreate(**values)


def test_expired_enquiry_is_hidden_from_list_and_detail(service_state):
    conn = service_state["conn"]
    now = service_state["clock"]

    result = enquiries.create_enquiry(
        conn,
        secret=service_state["secret"],
        visitor_session_id=str(uuid.uuid4()),
        visitor_expires_at=service_state["far_future"],
        payload=_payload(),
        retention_days=30,
    )

    assert enquiries.list_enquiries(conn, status=None, page=1, page_size=20)["total"] == 1
    assert enquiries.get_enquiry(conn, result.enquiry_id)["id"] == result.enquiry_id

    now["now"] += timedelta(days=31)

    listing = enquiries.list_enquiries(conn, status=None, page=1, page_size=20)
    assert listing["total"] == 0
    assert listing["counts"]["all"] == 0
    with pytest.raises(enquiries.ApiError) as excinfo:
        enquiries.get_enquiry(conn, result.enquiry_id)
    assert excinfo.value.status_code == 404


def test_retry_after_expiry_reports_unavailable(service_state):
    conn = service_state["conn"]
    now = service_state["clock"]
    payload = _payload()
    visitor_id = str(uuid.uuid4())

    created = enquiries.create_enquiry(
        conn,
        secret=service_state["secret"],
        visitor_session_id=visitor_id,
        visitor_expires_at=service_state["far_future"],
        payload=payload,
        retention_days=30,
    )
    assert created.created is True

    now["now"] += timedelta(days=31)

    with pytest.raises(enquiries.ApiError) as excinfo:
        enquiries.create_enquiry(
            conn,
            secret=service_state["secret"],
            visitor_session_id=visitor_id,
            visitor_expires_at=service_state["far_future"],
            payload=payload,
            retention_days=30,
        )
    assert excinfo.value.status_code == 410
    assert excinfo.value.code == "SUBMISSION_UNAVAILABLE"


def test_purge_removes_expired_enquiries_and_submissions(service_state):
    conn = service_state["conn"]
    now = service_state["clock"]

    enquiries.create_enquiry(
        conn,
        secret=service_state["secret"],
        visitor_session_id=str(uuid.uuid4()),
        visitor_expires_at=clock.to_iso(now["now"] + timedelta(hours=1)),
        payload=_payload(),
        retention_days=30,
    )
    assert conn.execute("SELECT COUNT(*) FROM enquiries").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM enquiry_submissions").fetchone()[0] == 1

    now["now"] += timedelta(days=31)
    counts = enquiries.purge_expired(conn)

    assert counts["enquiries"] == 1
    assert counts["submissions"] == 1
    assert conn.execute("SELECT COUNT(*) FROM enquiries").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM enquiry_submissions").fetchone()[0] == 0


def test_status_change_does_not_extend_retention(service_state):
    conn = service_state["conn"]
    now = service_state["clock"]

    result = enquiries.create_enquiry(
        conn,
        secret=service_state["secret"],
        visitor_session_id=str(uuid.uuid4()),
        visitor_expires_at=service_state["far_future"],
        payload=_payload(),
        retention_days=30,
    )
    original_expiry = enquiries.get_enquiry(conn, result.enquiry_id)["expires_at"]

    enquiries.change_status(conn, result.enquiry_id, new_status="handled", expected_row_version=1)
    assert enquiries.get_enquiry(conn, result.enquiry_id)["expires_at"] == original_expiry
