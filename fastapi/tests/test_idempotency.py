"""Tests for webhook deduplication by Chatwoot message id."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import respx
from fastapi.testclient import TestClient

from main import app


SECRET = "test-hmac-secret"


def _incoming(content: str, msg_id: int, conv_id: int = 42) -> dict[str, Any]:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "id": msg_id,  # Chatwoot's message id — the dedup key.
        "content": content,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": 100},
        "api_access_token": SECRET,
    }


@respx.mock
def test_duplicate_message_id_is_skipped() -> None:
    """Same message id arriving twice is processed once."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps({"reply": "ok", "escalate": False, "lang": "ru"}),
                "conversation_id": "c1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        r1 = client.post("/chatwoot/webhook", json=_incoming("hello", msg_id=999))
        r2 = client.post("/chatwoot/webhook", json=_incoming("hello", msg_id=999))
        time.sleep(0.25)  # let any flush complete

    assert r1.json() == {"queued": True}
    assert r2.json() == {"skipped": "duplicate"}
    # Only ONE Dify call, despite two identical webhooks.
    assert dify_route.call_count == 1


@respx.mock
def test_different_message_ids_both_processed() -> None:
    """Different message ids are processed independently."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps({"reply": "ok", "escalate": False, "lang": "ru"}),
                "conversation_id": "c1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        client.post("/chatwoot/webhook", json=_incoming("один", msg_id=1))
        time.sleep(0.25)
        client.post("/chatwoot/webhook", json=_incoming("два", msg_id=2))
        time.sleep(0.25)

    assert dify_route.call_count == 2


def test_message_without_id_is_processed() -> None:
    """Webhook lacking message id (legacy/malformed) is processed once;
    dedup gracefully no-ops."""
    payload = {
        "event": "message_created",
        "message_type": "incoming",
        "content": "no id here",
        "conversation": {"id": 42, "status": "pending"},
        "sender": {"id": 100},
        "api_access_token": SECRET,
        # NB: no "id" key
    }
    with respx.mock(assert_all_called=False) as router:
        router.post("http://dify.test/v1/chat-messages").mock(
            return_value=httpx.Response(
                200,
                json={
                    "answer": json.dumps({"reply": "ok", "escalate": False, "lang": "ru"}),
                    "conversation_id": "c1",
                },
            )
        )
        router.post(
            "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
        ).mock(return_value=httpx.Response(200, json={}))
        with TestClient(app) as client:
            r = client.post("/chatwoot/webhook", json=payload)
            time.sleep(0.25)

    assert r.json() == {"queued": True}


def test_state_change_events_are_not_deduped() -> None:
    """conversation_resolved / status_changed must not be deduped by id —
    they may legitimately repeat over a long conversation lifecycle."""
    resolve_payload = {
        "event": "conversation_resolved",
        "id": 12345,  # same id field, but should be ignored for non-message events
        "conversation": {"id": 42, "status": "resolved"},
        "api_access_token": SECRET,
    }
    with TestClient(app) as client:
        r1 = client.post("/chatwoot/webhook", json=resolve_payload)
        r2 = client.post("/chatwoot/webhook", json=resolve_payload)
    # Both reach the handover branch (not deduped).
    assert r1.json() == {"reset": True}
    assert r2.json() == {"reset": True}


@respx.mock
def test_failed_processing_releases_dedup_claim() -> None:
    """A crash AFTER the dedup mark must release the claim — otherwise
    Chatwoot's retry of the same message id is dropped as a 'duplicate'
    of an attempt that never completed, and the message is lost."""
    dify_route = respx.post("http://dify.test/v1/chat-messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "answer": json.dumps({"reply": "ok", "escalate": False, "lang": "ru"}),
                "conversation_id": "c1",
            },
        )
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app, raise_server_exceptions=False) as client:
        debouncer = client.app.state.debouncer
        real_enqueue = debouncer.enqueue

        async def boom(*args, **kwargs):
            raise RuntimeError("simulated crash inside processing")

        # First delivery crashes mid-processing → 500 back to Chatwoot.
        debouncer.enqueue = boom
        r1 = client.post("/chatwoot/webhook", json=_incoming("привет", msg_id=777))
        assert r1.status_code == 500

        # Chatwoot retries the same message id → must be processed, not
        # skipped as a duplicate.
        debouncer.enqueue = real_enqueue
        r2 = client.post("/chatwoot/webhook", json=_incoming("привет", msg_id=777))
        time.sleep(0.25)

    assert r2.json() == {"queued": True}
    assert dify_route.call_count == 1


def test_store_unmark_event_releases_claim(tmp_path) -> None:
    from db import Store

    store = Store(str(tmp_path / "state.sqlite"))
    assert store.try_mark_event("msg:7") is True
    assert store.try_mark_event("msg:7") is False
    store.unmark_event("msg:7")
    assert store.try_mark_event("msg:7") is True


def test_store_try_mark_event_is_atomic(tmp_path) -> None:
    """Direct DB test: try_mark_event returns True once, False after."""
    from db import Store

    store = Store(str(tmp_path / "state.sqlite"))
    assert store.try_mark_event("msg:42") is True
    assert store.try_mark_event("msg:42") is False
    assert store.try_mark_event("msg:43") is True


def test_store_prune_processed_events(tmp_path) -> None:
    from db import Store

    store = Store(str(tmp_path / "state.sqlite"))
    store.try_mark_event("msg:old")
    # Sleep is too slow; manipulate ts directly.
    import sqlite3

    with sqlite3.connect(str(tmp_path / "state.sqlite")) as conn:
        conn.execute("UPDATE processed_events SET ts = 0 WHERE event_key = 'msg:old'")
        conn.commit()
    store.try_mark_event("msg:fresh")
    pruned = store.prune_processed_events(older_than_sec=3600)
    assert pruned == 1
    # The recently-inserted row survives — and try_mark_event still
    # considers it a duplicate.
    assert store.try_mark_event("msg:fresh") is False
