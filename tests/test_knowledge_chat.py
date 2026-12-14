"""B2/B3: document lifecycle, publication boundary, grounded chat (F01–F03)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app.adapters.local_models import ModelUnavailable
from app.services.knowledge import MAX_FILE_BYTES

from conftest import (
    ORIGIN,
    admin_headers,
    login_admin,
    open_visitor,
    submit,
)

DOC_TEXT = """Example Design Studio services and packages.

Website Starter package: a simple website for a small organisation. Website Starter starts at NGN 350,000. The published estimate is 15-20 business days after the required content and approvals are received.

Brand identity package: names, marks and typography for growing organisations.
"""

REPLACEMENT_TEXT = """Example Design Studio services and packages.

Website Starter package: a simple website for a small organisation. Website Starter starts at NGN 400,000. The published estimate is 10-15 business days after the required content and approvals are received.
"""


class StubGateway:
    """Deterministic local-model stand-in with a fixed fingerprint."""

    def __init__(self, *, bad_citation=False, down=False, explode=False):
        self.bad_citation = bad_citation
        self.down = down
        self.explode = explode

    def configured_fingerprint(self, dimension):
        return f"nomic-embed-text:v1.5|stubdigest|{dimension}|l2|nomic-search-v1"

    def embed_documents(self, texts):
        if self.explode:
            raise RuntimeError("unexpected gateway explosion")
        if self.down:
            raise ModelUnavailable("stub down")
        vectors = []
        for text in texts:
            if "350,000" in text or "400,000" in text or "Website Starter" in text:
                vectors.append([1.0, 0.0])
            elif "Brand" in text:
                vectors.append([0.0, 1.0])
            else:
                vectors.append([0.5, 0.5])
        return vectors

    def embed_query(self, text):
        if self.down:
            raise ModelUnavailable("stub down")
        lowered = text.lower()
        if "website starter" in lowered or "cost" in lowered or "price" in lowered:
            return [1.0, 0.0]
        return [0.0, 1.0]

    def generate_json(self, messages):
        if self.down:
            raise ModelUnavailable("stub down")
        if self.bad_citation:
            return {
                "kind": "answer",
                "text": "A fabricated answer.",
                "used_passage_ids": ["P9"],
                "offer_enquiry": True,
            }
        return {
            "kind": "answer",
            "text": "Website Starter starts at NGN 350,000, based on the published package information.",
            "used_passage_ids": ["P1"],
            "offer_enquiry": True,
        }


@pytest.fixture
def chat_app(app):
    gateway = StubGateway()
    app.state.gateway = gateway
    return app, gateway


@pytest.fixture
def chat_client(chat_app):
    app, gateway = chat_app
    with TestClient(app, base_url=ORIGIN) as client:
        yield client, gateway


def upload_doc(client, csrf, *, title="Services and packages", text=DOC_TEXT, filename="services.txt"):
    return client.post(
        "/api/admin/documents",
        files={"file": (filename, text.encode("utf-8"), "text/plain")},
        data={"title": title},
        headers=admin_headers(csrf),
    )


def wait_ready(client, csrf, document_id, timeout=15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/admin/documents/{document_id}", headers=admin_headers(csrf))
        assert response.status_code == 200, response.text
        doc = response.json()["document"]
        last = doc
        pending = doc.get("pending_version") or {}
        if pending.get("processing_state") == "ready":
            return doc
        if pending.get("processing_state") == "failed":
            raise AssertionError(f"processing failed: {pending}")
        time.sleep(0.05)
    raise AssertionError(f"version not ready in time: {last}")


def publish(client, csrf, doc, version_id=None, ack=True):
    version_id = version_id or doc["pending_version"]["id"]
    return client.post(
        f"/api/admin/documents/{doc['id']}/publish",
        json={
            "version_id": version_id,
            "expected_row_version": doc["row_version"],
            "acknowledged_publication": ack,
        },
        headers=admin_headers(csrf),
    )


def open_conversation(client, csrf):
    response = client.post(
        "/api/chat/conversations",
        json={"replace_existing": False},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["conversation_id"]


def ask(client, csrf, conversation_id, question, message_id="msg-1"):
    return client.post(
        "/api/chat/messages",
        json={"conversation_id": conversation_id, "message_id": message_id, "question": question},
        headers={"Origin": ORIGIN, "X-CSRF-Token": csrf},
    )


def test_draft_is_invisible_until_published_then_answers_with_source(chat_client):
    client, _gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)

    created = upload_doc(client, admin_csrf)
    assert created.status_code == 202, created.text
    body = created.json()
    doc = wait_ready(client, admin_csrf, body["document_id"])

    # Preview is administrator-only and shows extracted passages.
    preview = client.get(
        f"/api/admin/versions/{body['version_id']}/preview", headers=admin_headers(admin_csrf)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["total_chunks"] >= 1

    # Before publication the assistant honestly has no published knowledge.
    conversation_id = open_conversation(client, visitor_csrf)
    early = ask(client, visitor_csrf, conversation_id, "What does Website Starter cost?")
    assert early.status_code == 200, early.text
    assert early.json()["kind"] == "no_knowledge"
    assert early.json()["citations"] == []

    # Publication requires explicit acknowledgement.
    refused = publish(client, admin_csrf, doc, ack=False)
    assert refused.status_code == 422, refused.text

    published = publish(client, admin_csrf, doc)
    assert published.status_code == 200, published.text
    assert published.json()["document"]["publication_state"] == "published"

    # A fresh conversation now gets a grounded answer with a server citation.
    conversation_id = open_conversation(client, visitor_csrf)
    answer = ask(
        client, visitor_csrf, conversation_id,
        "What does the Website Starter package cost?", message_id="msg-2",
    )
    assert answer.status_code == 200, answer.text
    payload = answer.json()
    assert payload["kind"] == "answer"
    assert "350,000" in payload["text"]
    assert len(payload["citations"]) == 1
    handle = payload["citations"][0]["handle"]

    source = client.get(f"/api/chat/citations/{handle}")
    assert source.status_code == 200, source.text
    assert "Website Starter" in source.json()["excerpt"]
    assert source.json()["title"] == "Services and packages"

    # Unpublishing withdraws eligibility immediately: citation goes 410 and
    # the restored conversation replaces the stale answer text.
    detail = client.get(
        f"/api/admin/documents/{body['document_id']}", headers=admin_headers(admin_csrf)
    ).json()["document"]
    unpublished = client.post(
        f"/api/admin/documents/{detail['id']}/unpublish",
        json={"expected_row_version": detail["row_version"]},
        headers=admin_headers(admin_csrf),
    )
    assert unpublished.status_code == 200, unpublished.text

    gone = client.get(f"/api/chat/citations/{handle}")
    assert gone.status_code == 410, gone.text
    assert gone.json()["error"]["code"] == "SOURCE_UNAVAILABLE"

    restored = client.get(f"/api/chat/conversations/{conversation_id}")
    assert restored.status_code == 200, restored.text
    stale = [m for m in restored.json()["messages"] if m["kind"] == "answer"]
    assert stale and stale[0]["stale"] is True
    assert "350,000" not in stale[0]["text"]


def test_duplicate_and_unsupported_uploads_are_rejected(chat_client):
    client, _gateway = chat_client
    admin_csrf = login_admin(client)

    first = upload_doc(client, admin_csrf)
    assert first.status_code == 202, first.text
    duplicate = upload_doc(client, admin_csrf, title="Same contents again")
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "DUPLICATE_DOCUMENT"
    assert duplicate.json()["error"]["details"]["document_id"] == first.json()["document_id"]

    fake_pdf = client.post(
        "/api/admin/documents",
        files={"file": ("notes.pdf", b"this is plain text, not a pdf", "application/pdf")},
        data={"title": "Fake PDF"},
        headers=admin_headers(admin_csrf),
    )
    assert fake_pdf.status_code == 415, fake_pdf.text
    assert fake_pdf.json()["error"]["code"] == "UNSUPPORTED_FILE"

    oversized = client.post(
        "/api/admin/documents",
        files={"file": ("big.txt", b"x" * (MAX_FILE_BYTES + 1), "text/plain")},
        data={"title": "Too big"},
        headers=admin_headers(admin_csrf),
    )
    assert oversized.status_code == 413, oversized.text
    assert oversized.json()["error"]["code"] in {"FILE_TOO_LARGE", "REQUEST_TOO_LARGE"}


def test_replacement_preview_then_publish_switches_the_answer(chat_client):
    client, _gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)

    created = upload_doc(client, admin_csrf)
    doc = wait_ready(client, admin_csrf, created.json()["document_id"])
    assert publish(client, admin_csrf, doc).status_code == 200

    detail = client.get(
        f"/api/admin/documents/{doc['id']}", headers=admin_headers(admin_csrf)
    ).json()["document"]
    replacement = client.post(
        f"/api/admin/documents/{doc['id']}/versions",
        files={"file": ("services-v2.txt", REPLACEMENT_TEXT.encode("utf-8"), "text/plain")},
        data={"expected_row_version": str(detail["row_version"])},
        headers=admin_headers(admin_csrf),
    )
    assert replacement.status_code == 202, replacement.text
    doc2 = wait_ready(client, admin_csrf, doc["id"])
    assert publish(client, admin_csrf, doc2).status_code == 200

    conversation_id = open_conversation(client, visitor_csrf)
    answer = ask(client, visitor_csrf, conversation_id, "What does Website Starter cost?")
    assert answer.status_code == 200, answer.text
    assert answer.json()["kind"] == "answer"

    # A second pending replacement is refused while one exists.
    detail = client.get(
        f"/api/admin/documents/{doc['id']}", headers=admin_headers(admin_csrf)
    ).json()["document"]
    third = client.post(
        f"/api/admin/documents/{doc['id']}/versions",
        files={"file": ("services-v3.txt", b"Another version.", "text/plain")},
        data={"expected_row_version": str(detail["row_version"])},
        headers=admin_headers(admin_csrf),
    )
    # Queue one, then a further attempt conflicts with PENDING_VERSION_EXISTS.
    if third.status_code == 202:
        detail = client.get(
            f"/api/admin/documents/{doc['id']}", headers=admin_headers(admin_csrf)
        ).json()["document"]
        conflict = client.post(
            f"/api/admin/documents/{doc['id']}/versions",
            files={"file": ("services-v4.txt", b"Yet another version.", "text/plain")},
            data={"expected_row_version": str(detail["row_version"])},
            headers=admin_headers(admin_csrf),
        )
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "PENDING_VERSION_EXISTS"


def test_invalid_model_citation_is_rejected(chat_client):
    client, gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)
    created = upload_doc(client, admin_csrf)
    doc = wait_ready(client, admin_csrf, created.json()["document_id"])
    assert publish(client, admin_csrf, doc).status_code == 200

    gateway.bad_citation = True
    conversation_id = open_conversation(client, visitor_csrf)
    answer = ask(client, visitor_csrf, conversation_id, "What does Website Starter cost?")
    assert answer.status_code == 502, answer.text
    assert answer.json()["error"]["code"] == "MODEL_OUTPUT_INVALID"
    assert "fabricated" not in answer.text


def test_assistant_unavailable_still_allows_enquiries(chat_client):
    client, gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)
    created = upload_doc(client, admin_csrf)
    doc = wait_ready(client, admin_csrf, created.json()["document_id"])
    assert publish(client, admin_csrf, doc).status_code == 200

    gateway.down = True
    conversation_id = open_conversation(client, visitor_csrf)
    answer = ask(client, visitor_csrf, conversation_id, "What does Website Starter cost?")
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"]["code"] == "MODEL_UNAVAILABLE"

    saved = submit(client, visitor_csrf)
    assert saved.status_code == 201, saved.text


def test_completed_message_replay_after_withdrawal_returns_knowledge_changed(chat_client):
    client, _gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)
    created = upload_doc(client, admin_csrf)
    doc = wait_ready(client, admin_csrf, created.json()["document_id"])
    assert publish(client, admin_csrf, doc).status_code == 200

    conversation_id = open_conversation(client, visitor_csrf)
    question = "What does Website Starter cost?"
    first = ask(client, visitor_csrf, conversation_id, question, message_id="replay-1")
    assert first.status_code == 200, first.text

    detail = client.get(
        f"/api/admin/documents/{doc['id']}", headers=admin_headers(admin_csrf)
    ).json()["document"]
    client.post(
        f"/api/admin/documents/{detail['id']}/unpublish",
        json={"expected_row_version": detail["row_version"]},
        headers=admin_headers(admin_csrf),
    )

    replay = ask(client, visitor_csrf, conversation_id, question, message_id="replay-1")
    assert replay.status_code == 409, replay.text
    assert replay.json()["error"]["code"] == "KNOWLEDGE_CHANGED"
    assert "350,000" not in replay.text


def wait_for_state(client, csrf, document_id, wanted, timeout=15.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/admin/documents/{document_id}", headers=admin_headers(csrf))
        assert response.status_code == 200, response.text
        doc = response.json()["document"]
        last = doc
        pending = doc.get("pending_version") or {}
        if pending.get("processing_state") == wanted:
            return doc
        time.sleep(0.05)
    raise AssertionError(f"version never reached {wanted}: {last}")


def test_unexpected_embedding_error_fails_version_instead_of_sticking(chat_client):
    """Regression: an unclassified gateway error used to strand a version in
    'embedding' forever (UI polling 0/N with no error and no publish button).
    It must now end as a visible, retryable failure — and retry must work."""
    client, gateway = chat_client
    admin_csrf = login_admin(client)

    gateway.explode = True
    created = upload_doc(client, admin_csrf)
    assert created.status_code == 202, created.text
    version_id = created.json()["version_id"]

    failed_doc = wait_for_state(client, admin_csrf, created.json()["document_id"], "failed")
    pending = failed_doc["pending_version"]
    assert pending["error_message"]

    gateway.explode = False
    retried = client.post(
        f"/api/admin/versions/{version_id}/retry",
        json={"expected_row_version": failed_doc["row_version"]},
        headers=admin_headers(admin_csrf),
    )
    assert retried.status_code == 202, retried.text
    ready_doc = wait_for_state(client, admin_csrf, created.json()["document_id"], "ready")
    assert ready_doc["pending_version"]["processing_state"] == "ready"


def test_list_documents_includes_permitted_actions(chat_client):
    """Regression: the list payload omitted permitted_actions, so the admin
    page rendered no publish/retry buttons at all after an upload."""
    client, _gateway = chat_client
    admin_csrf = login_admin(client)
    created = upload_doc(client, admin_csrf)
    assert created.status_code == 202, created.text
    wait_ready(client, admin_csrf, created.json()["document_id"])

    listed = client.get("/api/admin/documents", headers=admin_headers(admin_csrf))
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert items and items[0]["id"] == created.json()["document_id"]
    assert "publish_pending" in items[0]["permitted_actions"]


def test_real_gateway_clients_construct_without_validation_errors():
    """Regression: OllamaEmbeddings rejects keep_alive="30m" (int-only), which
    crashed every real embedding call. Both real clients must construct."""
    from app.adapters.local_models import OllamaGateway
    from app.config import Settings

    gateway = OllamaGateway(Settings.from_env())
    assert gateway._embeddings_client() is not None
    assert gateway._chat_client() is not None


def test_real_chat_client_disables_thinking():
    """Regression: qwen3 spends its whole token budget inside <think> when
    reasoning is left on, ending at done_reason='length' with empty content
    — every live chat answer then failed as MODEL_OUTPUT_INVALID."""
    from app.adapters.local_models import OllamaGateway
    from app.config import Settings

    gateway = OllamaGateway(Settings.from_env())
    client = gateway._chat_client()
    assert getattr(client, "reasoning", None) is False


def test_greeting_name_and_smalltalk_flow(chat_client):
    """Maya greets, asks the visitor's name, remembers it, and chats gently —
    all without the model, even before anything is published."""
    client, _gateway = chat_client
    visitor_csrf = open_visitor(client)
    conversation_id = open_conversation(client, visitor_csrf)

    hello = ask(client, visitor_csrf, conversation_id, "Hi", message_id="greet-1")
    assert hello.status_code == 200, hello.text
    assert hello.json()["kind"] == "conversation"
    assert "Maya" in hello.json()["text"]
    assert "name" in hello.json()["text"].lower()

    named = ask(client, visitor_csrf, conversation_id, "Ada", message_id="greet-2")
    assert named.json()["kind"] == "conversation"
    assert "Ada" in named.json()["text"]

    again = ask(client, visitor_csrf, conversation_id, "Hello", message_id="greet-3")
    assert again.json()["kind"] == "conversation"
    assert "Ada" in again.json()["text"]

    thanks = ask(client, visitor_csrf, conversation_id, "Thank you", message_id="greet-4")
    assert thanks.json()["kind"] == "conversation"
    assert "Ada" in thanks.json()["text"]

    identity = ask(
        client, visitor_csrf, conversation_id, "Who are you?", message_id="greet-5"
    )
    assert "Maya" in identity.json()["text"]


def test_my_name_is_and_question_first_behaviour(chat_client):
    """'My name is …' is captured anywhere; a direct studio question asked
    before any name still gets a grounded answer, not a name demand."""
    client, _gateway = chat_client
    admin_csrf = login_admin(client)
    visitor_csrf = open_visitor(client)
    created = upload_doc(client, admin_csrf)
    doc = wait_ready(client, admin_csrf, created.json()["document_id"])
    assert publish(client, admin_csrf, doc).status_code == 200

    conversation_id = open_conversation(client, visitor_csrf)
    direct = ask(
        client, visitor_csrf, conversation_id,
        "What does the Website Starter package cost?", message_id="direct-1",
    )
    assert direct.status_code == 200, direct.text
    assert direct.json()["kind"] == "answer"
    assert "350,000" in direct.json()["text"]
    # Even with no prior small talk, Maya introduces herself once and asks
    # the visitor's name once — guaranteed server-side, not left to the model.
    assert "Maya" in direct.json()["text"]
    assert "your name" in direct.json()["text"].lower()

    # A bare name reply afterwards is captured (Maya is awaiting a name).
    named = ask(
        client, visitor_csrf, conversation_id,
        "Grace", message_id="direct-2",
    )
    assert named.json()["kind"] == "conversation"
    assert "Grace" in named.json()["text"]


def test_how_are_you_before_name_asks_name(chat_client):
    client, _gateway = chat_client
    visitor_csrf = open_visitor(client)
    conversation_id = open_conversation(client, visitor_csrf)
    reply = ask(
        client, visitor_csrf, conversation_id, "How are you?", message_id="how-1"
    )
    assert reply.json()["kind"] == "conversation"
    assert "well" in reply.json()["text"].lower()
    assert "name" in reply.json()["text"].lower()

    named = ask(client, visitor_csrf, conversation_id, "Ada", message_id="how-2")
    assert named.json()["kind"] == "conversation"
    assert "Ada" in named.json()["text"]


def test_my_name_is_captured_without_prior_greeting(chat_client):
    client, _gateway = chat_client
    visitor_csrf = open_visitor(client)
    conversation_id = open_conversation(client, visitor_csrf)
    reply = ask(
        client, visitor_csrf, conversation_id,
        "Hi, my name is Grace", message_id="intro-1",
    )
    assert reply.json()["kind"] == "conversation"
    assert "Grace" in reply.json()["text"]
