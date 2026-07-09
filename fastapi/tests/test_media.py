"""Tests for attachment handling.

Behaviour: any incoming message with an `attachments` array (image,
voice, video, file, sticker, location, contact card, ...) gets a polite
"please type text" notice and is dropped before Dify / debounce / off-
hours. Captions are dropped along with the media.
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import respx
from fastapi.testclient import TestClient

from main import app


SECRET = "test-hmac-secret"


def _msg_with_attachment(
    file_type: str = "image",
    content: str = "",
    conv_id: int = 42,
    contact_id: int = 100,
) -> dict[str, Any]:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "content": content,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": contact_id},
        "attachments": [
            {
                "id": 999,
                "file_type": file_type,
                "data_url": "https://example.com/file.bin",
            }
        ],
        "api_access_token": SECRET,
    }


@respx.mock
def test_image_only_returns_media_notice() -> None:
    """Image with no caption → notice sent, no Dify call."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(200, json={"answer": "{}", "conversation_id": "x"})
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json=_msg_with_attachment("image"))
        time.sleep(0.25)

    body = r.json()
    assert body == {"skipped": "media", "count": 1}
    assert not dify_route.called
    assert msg_route.call_count == 1
    sent = json.loads(msg_route.calls.last.request.content)
    assert "не могу обработать вложения" in sent["content"]
    assert sent["message_type"] == "outgoing"
    assert sent["private"] is False


@respx.mock
def test_voice_note_returns_media_notice() -> None:
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(200, json={"answer": "{}", "conversation_id": "x"})
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json=_msg_with_attachment("audio"))
        time.sleep(0.25)

    assert r.json() == {"skipped": "media", "count": 1}
    assert not dify_route.called
    assert msg_route.call_count == 1


@respx.mock
def test_attachment_with_caption_still_returns_media_notice() -> None:
    """Caption text is dropped along with the attachment — the user
    can re-ask as plain text."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(200, json={"answer": "{}", "conversation_id": "x"})
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        payload = _msg_with_attachment("image", content="что это такое?")
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.25)

    assert r.json() == {"skipped": "media", "count": 1}
    assert not dify_route.called
    # One notice, not two (no separate text reply for the caption).
    assert msg_route.call_count == 1


@respx.mock
def test_multiple_attachments_send_one_notice() -> None:
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = _msg_with_attachment("image")
    payload["attachments"].append(
        {"id": 1000, "file_type": "audio", "data_url": "https://example.com/a.ogg"}
    )

    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.25)

    assert r.json() == {"skipped": "media", "count": 2}
    assert msg_route.call_count == 1


@respx.mock
def test_text_only_message_still_calls_dify() -> None:
    """Sanity: messages without attachments take the normal Dify path."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps(
                    {"reply": "ответ", "escalate": False, "lang": "ru"}
                ),
                "conversation_id": "c1",
            },
        )
    )
    msg_route = respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {
        "event": "message_created",
        "message_type": "incoming",
        "content": "обычный текст",
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100},
        "api_access_token": SECRET,
    }

    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.25)

    assert r.json() == {"queued": True}
    assert dify_route.called
    assert msg_route.called


@respx.mock
def test_empty_attachments_list_treated_as_text() -> None:
    """`attachments: []` (explicit empty list) must NOT route into media path."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps(
                    {"reply": "ok", "escalate": False, "lang": "ru"}
                ),
                "conversation_id": "c1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {
        "event": "message_created",
        "message_type": "incoming",
        "content": "просто текст",
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100},
        "attachments": [],
        "api_access_token": SECRET,
    }

    with TestClient(app) as client:
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.25)

    assert r.json() == {"queued": True}
    assert dify_route.called
