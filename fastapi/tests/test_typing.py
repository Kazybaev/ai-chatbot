"""Tests for the WhatsApp typing-indicator path.

The typing indicator is a fire-and-forget presence push to Evolution
that happens BEFORE the message enters the debouncer, so the user sees
"печатает..." for the full debounce + Dify wait. The actual call to
Evolution is async-tasked, so we test:

  * The helper that extracts a phone number from various Chatwoot
    webhook payload shapes (identifier / phone_number / conv.meta).
  * That `chatwoot_webhook` schedules a `send_presence` task when a
    valid contact identifier is present in the payload.
  * That the rate-limit / media / off-hours fast paths DO NOT fire
    a typing indicator (those paths reply immediately and the
    indicator would be misleading).
"""

from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from config import get_settings
from main import _extract_whatsapp_number, app


SECRET = "test-hmac-secret"


# ---------- _extract_whatsapp_number unit tests ----------------------


def test_extract_from_identifier_plain_digits():
    payload = {"sender": {"identifier": "996700000000"}}
    assert _extract_whatsapp_number(payload) == "996700000000"


def test_extract_from_identifier_with_jid_suffix():
    payload = {"sender": {"identifier": "996700000000@s.whatsapp.net"}}
    assert _extract_whatsapp_number(payload) == "996700000000"


def test_extract_from_identifier_with_plus_and_spaces():
    payload = {"sender": {"identifier": "+996 700 000 000"}}
    assert _extract_whatsapp_number(payload) == "996700000000"


def test_extract_falls_back_to_phone_number():
    payload = {"sender": {"identifier": None, "phone_number": "+996700000000"}}
    assert _extract_whatsapp_number(payload) == "996700000000"


def test_extract_falls_back_to_conversation_meta():
    payload = {
        "sender": {},
        "conversation": {"meta": {"sender": {"identifier": "996700000000"}}},
    }
    assert _extract_whatsapp_number(payload) == "996700000000"


def test_extract_returns_none_when_nothing_usable():
    payload = {"sender": {}, "conversation": {}}
    assert _extract_whatsapp_number(payload) is None


def test_extract_survives_null_meta_and_null_sender():
    """Chatwoot may send explicit nulls; `.get(key, {})` does NOT default
    on null values, so each hop needs a real guard. A crash here happens
    after the dedup mark and would silently lose the message."""
    assert _extract_whatsapp_number({"sender": None, "conversation": {"meta": None}}) is None
    assert _extract_whatsapp_number({"conversation": {"meta": {"sender": None}}}) is None
    payload = {
        "sender": None,
        "conversation": {"meta": {"sender": {"identifier": "996700000000@s.whatsapp.net"}}},
    }
    assert _extract_whatsapp_number(payload) == "996700000000"


# ---------- integration tests via webhook ----------------------------


def _incoming_with_phone(content: str = "привет", phone: str = "996700000000") -> dict:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "content": content,
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100, "identifier": phone},
        "api_access_token": SECRET,
    }


@respx.mock
def test_text_message_fires_typing_indicator() -> None:
    """A normal text message must trigger send_presence before the
    Dify call (which is queued via the debouncer)."""
    respx.post("http://dify.test/v1/chat-messages").mock(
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
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        # Patch EvolutionClient.send_presence on the live app instance.
        client.app.state.evolution.send_presence = AsyncMock(return_value=True)

        r = client.post("/chatwoot/webhook", json=_incoming_with_phone())
        # Yield enough for the fire-and-forget task to actually run.
        time.sleep(0.3)

    assert r.json() == {"queued": True}
    assert client.app.state.evolution.send_presence.await_count == 1
    call = client.app.state.evolution.send_presence.await_args
    # Positional args: (instance, number, presence, delay_ms)
    assert call.args[1] == "996700000000"
    assert call.args[2] == "composing"


@respx.mock
def test_no_typing_indicator_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TYPING_INDICATOR_ENABLED", "false")
    get_settings.cache_clear()

    respx.post("http://dify.test/v1/chat-messages").mock(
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
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        client.app.state.evolution.send_presence = AsyncMock(return_value=True)

        client.post("/chatwoot/webhook", json=_incoming_with_phone())
        time.sleep(0.3)

    assert client.app.state.evolution.send_presence.await_count == 0


@respx.mock
def test_no_typing_indicator_for_media() -> None:
    """Attachments take the media fast-path and reply immediately —
    no typing indicator should fire."""
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    payload = {
        "event": "message_created",
        "message_type": "incoming",
        "content": "",
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100, "identifier": "996700000000"},
        "attachments": [{"id": 1, "file_type": "image", "data_url": "x"}],
        "api_access_token": SECRET,
    }

    with TestClient(app) as client:
        client.app.state.evolution.send_presence = AsyncMock(return_value=True)
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.3)

    assert r.json() == {"skipped": "media", "count": 1}
    assert client.app.state.evolution.send_presence.await_count == 0


@respx.mock
def test_no_typing_indicator_for_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_MAX_MESSAGES", "1")
    get_settings.cache_clear()

    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post("http://dify.test/v1/chat-messages").mock(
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

    with TestClient(app) as client:
        client.app.state.evolution.send_presence = AsyncMock(return_value=True)
        # First message — typing fires (under the limit).
        client.post("/chatwoot/webhook", json=_incoming_with_phone("one"))
        # Second message — over the limit, escalates. No typing on THIS message.
        client.post("/chatwoot/webhook", json=_incoming_with_phone("two"))
        time.sleep(0.3)

    # Exactly 1 typing call — for the first message only.
    assert client.app.state.evolution.send_presence.await_count == 1


@respx.mock
def test_no_typing_indicator_when_phone_missing() -> None:
    """Webhook without identifier/phone_number — typing skipped gracefully."""
    respx.post("http://dify.test/v1/chat-messages").mock(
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
        "content": "привет",
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100},  # no identifier / phone_number
        "api_access_token": SECRET,
    }

    with TestClient(app) as client:
        client.app.state.evolution.send_presence = AsyncMock(return_value=True)
        r = client.post("/chatwoot/webhook", json=payload)
        time.sleep(0.3)

    assert r.json() == {"queued": True}
    assert client.app.state.evolution.send_presence.await_count == 0


# ---------- EvolutionClient.send_presence unit test ------------------


@pytest.mark.asyncio
async def test_send_presence_returns_true_on_2xx():
    from evolution import EvolutionClient

    with respx.mock() as router:
        route = router.post(
            "http://evolution.test/chat/sendPresence/test-instance"
        ).mock(return_value=httpx.Response(200, json={"presence": "composing"}))

        client = EvolutionClient("http://evolution.test", "test-key")
        ok = await client.send_presence("test-instance", "996700000000", "composing", 5000)
        await client.aclose()

    assert ok is True
    assert route.called
    body = json.loads(route.calls.last.request.content)
    assert body == {"number": "996700000000", "presence": "composing", "delay": 5000}


@pytest.mark.asyncio
async def test_send_presence_returns_false_on_http_error():
    from evolution import EvolutionClient

    with respx.mock() as router:
        router.post(
            "http://evolution.test/chat/sendPresence/test-instance"
        ).mock(side_effect=httpx.ConnectError("boom"))

        client = EvolutionClient("http://evolution.test", "test-key")
        ok = await client.send_presence("test-instance", "996700000000")
        await client.aclose()

    assert ok is False
