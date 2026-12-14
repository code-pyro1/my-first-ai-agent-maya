"""Server-rendered pages and the retention notice wording (PRD sections 5, 6, 12.4)."""

from __future__ import annotations

from dataclasses import replace

from app.main import retention_notice


def test_landing_page_renders_notice_with_effective_days(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "Your enquiry is available to the team for 30 days unless deleted earlier." in html
    assert "No email is sent by this demo." in html


def test_landing_page_has_revamped_studio_sections(client):
    html = client.get("/").text
    for marker in (
        'id="services"',
        'id="packages"',
        'id="process"',
        'id="about"',
        "Ask Maya a question",
        "Website Starter",
        "from NGN 350,000",
        "Maya · Studio assistant",
    ):
        assert marker in html, marker
    # Chat answers are no longer rendered with a visible source panel.
    assert "source-box" not in html


def test_enquiry_page_renders_form(client):
    response = client.get("/enquiry")
    assert response.status_code == 200
    html = response.text
    assert 'name="enquiry"' in html or 'id="enquiry"' in html
    assert "Example Design Studio" in html


def test_admin_pages_redirect_to_login_when_signed_out(client):
    for path in ("/admin/enquiries", "/admin/documents", "/admin/system"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303, path
        assert response.headers["location"] == "/admin/login"


def test_admin_root_redirects_to_inbox(client):
    response = client.get("/admin", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/enquiries"


def test_retention_notice_reflects_configured_days(settings):
    custom = replace(settings, enquiry_retention_days=14)
    notice = retention_notice(custom)
    assert "for 14 days unless deleted earlier" in notice
    assert "No email is sent by this demo." in notice


def test_unknown_page_returns_safe_404_envelope(client):
    response = client.get("/no-such-page")
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "NOT_FOUND"
    assert "request_id" in body
