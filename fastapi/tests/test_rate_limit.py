"""Tests for the per-contact rate limiter.

Two layers:
  * unit tests for Store.record_message_and_count (count, prune, isolation)
  * integration test via the webhook handler (N+1 messages → escalation
    with reason=rate_limited)
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from config import get_settings
from db import Store
from main import app


# ---------- unit tests -----------------------------------------------


def test_record_message_and_count_counts_correctly(tmp_path) -> None:
    store = Store(str(tmp_path / "state.sqlite"))
    for _ in range(5):
        n = store.record_message_and_count(contact_id=1, window_sec=60)
    assert n == 5


def test_record_message_and_count_prunes_old_entries(tmp_path) -> None:
    """Entries older than window_sec must be pruned before counting."""
    store = Store(str(tmp_path / "state.sqlite"))
    # 0-second window → every previous entry is "old".
    for _ in range(3):
        n = store.record_message_and_count(contact_id=1, window_sec=0)
    # Each call deletes prior rows for this contact, then inserts a fresh one.
    assert n == 1


def test_record_message_and_count_isolates_contacts(tmp_path) -> None:
    store = Store(str(tmp_path / "state.sqlite"))
    for _ in range(4):
        store.record_message_and_count(contact_id=1, window_sec=60)
    n2 = store.record_message_and_count(contact_id=2, window_sec=60)
    n1 = store.record_message_and_count(contact_id=1, window_sec=60)
    assert n2 == 1
    assert n1 == 5


# ---------- integration test via webhook -----------------------------


SECRET = "test-hmac-secret"


def _incoming(content: str, conv_id: int = 42, contact_id: int = 100) -> dict:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "content": content,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": contact_id},
        "api_access_token": SECRET,
    }


def test_rate_limit_triggers_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Send max+1 messages — the last one must escalate with reason=rate_limited."""
    monkeypatch.setenv("RATE_LIMIT_MAX_MESSAGES", "2")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_SEC", "60")
    get_settings.cache_clear()

    with respx.mock(assert_all_called=False) as router:
        # The first 2 messages enqueue into the debouncer; we mock Dify so
        # the flush doesn't crash. The 3rd message short-circuits via the
        # rate-limit path and never reaches Dify.
        router.post("http://dify.test/v1/chat-messages").mock(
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
        msg_route = router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))
        toggle_route = router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            r1 = client.post("/chatwoot/webhook", json=_incoming("msg1"))
            r2 = client.post("/chatwoot/webhook", json=_incoming("msg2"))
            r3 = client.post("/chatwoot/webhook", json=_incoming("msg3"))
            # Drain the debouncer so any in-flight Dify call resolves
            # before TestClient tears down the event loop.
            time.sleep(0.25)

    assert r1.json() == {"queued": True}
    assert r2.json() == {"queued": True}
    body = r3.json()
    assert body["escalated"] == "rate_limited"
    assert body["count"] == 3

    # The notice + private note both got sent, and status toggled to open.
    notice_posts = [
        json.loads(call.request.content)
        for call in msg_route.calls
        if call.request.url.path.endswith("/messages")
    ]
    rate_limit_notices = [p for p in notice_posts if "Слишком много" in p.get("content", "")]
    rate_limit_notes = [p for p in notice_posts if p.get("private") and "rate_limited" in p.get("content", "")]
    assert len(rate_limit_notices) == 1
    assert len(rate_limit_notes) == 1
    assert toggle_route.called


def test_rate_limit_disabled_when_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """RATE_LIMIT_MAX_MESSAGES=0 disables the limiter entirely."""
    monkeypatch.setenv("RATE_LIMIT_MAX_MESSAGES", "0")
    get_settings.cache_clear()

    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(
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
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            responses = [
                client.post("/chatwoot/webhook", json=_incoming(f"m{i}"))
                for i in range(5)
            ]
            time.sleep(0.25)

    for r in responses:
        assert r.json() == {"queued": True}


def test_rate_limit_isolated_per_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two different contacts have independent quotas."""
    monkeypatch.setenv("RATE_LIMIT_MAX_MESSAGES", "2")
    get_settings.cache_clear()

    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(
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
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/55/messages"
        ).mock(return_value=httpx.Response(200, json={}))

        with TestClient(app) as client:
            # Contact 100 sends 2 messages — both fine.
            client.post("/chatwoot/webhook", json=_incoming("a", conv_id=42, contact_id=100))
            r2 = client.post("/chatwoot/webhook", json=_incoming("b", conv_id=42, contact_id=100))
            # Contact 200 sends 2 fresh messages — still fine, separate quota.
            r3 = client.post("/chatwoot/webhook", json=_incoming("a", conv_id=55, contact_id=200))
            r4 = client.post("/chatwoot/webhook", json=_incoming("b", conv_id=55, contact_id=200))
            time.sleep(0.25)

    assert r2.json() == {"queued": True}
    assert r3.json() == {"queued": True}
    assert r4.json() == {"queued": True}
