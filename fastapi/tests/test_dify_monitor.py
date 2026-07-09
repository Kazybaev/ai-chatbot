"""Tests for the Dify-down detector + Telegram alert."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from config import get_settings
from db import Store
from dify_monitor import DifyFailureMonitor
from main import app
from notifier import TelegramNotifier


@pytest.fixture
def _short_alert_window(monkeypatch):
    monkeypatch.setenv("DIFY_FAILURE_WINDOW_SEC", "600")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_THRESHOLD", "3")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_COOLDOWN_SEC", "1800")
    get_settings.cache_clear()


# ---------- DifyFailureMonitor unit tests ----------------------------


@pytest.mark.asyncio
async def test_alert_fires_at_threshold(tmp_path, _short_alert_window):
    store = Store(str(tmp_path / "state.sqlite"))
    notifier = AsyncMock(spec=TelegramNotifier)
    notifier.send = AsyncMock(return_value=True)
    settings = get_settings()
    monitor = DifyFailureMonitor(store=store, notifier=notifier, settings=settings)

    # First two below threshold — no alert.
    await monitor.record_failure(conv_id=1)
    await monitor.record_failure(conv_id=2)
    assert notifier.send.await_count == 0

    # Third crosses threshold — alert.
    await monitor.record_failure(conv_id=3)
    assert notifier.send.await_count == 1
    text = notifier.send.await_args.args[0]
    assert "Dify failing" in text


@pytest.mark.asyncio
async def test_cooldown_suppresses_repeat_alerts(tmp_path, _short_alert_window):
    store = Store(str(tmp_path / "state.sqlite"))
    notifier = AsyncMock(spec=TelegramNotifier)
    notifier.send = AsyncMock(return_value=True)
    settings = get_settings()
    monitor = DifyFailureMonitor(store=store, notifier=notifier, settings=settings)

    for i in range(10):
        await monitor.record_failure(conv_id=i)

    # Only one alert across 10 failures — cooldown prevents spam.
    assert notifier.send.await_count == 1


@pytest.mark.asyncio
async def test_recovery_alert_fires_after_success(tmp_path, _short_alert_window):
    store = Store(str(tmp_path / "state.sqlite"))
    notifier = AsyncMock(spec=TelegramNotifier)
    notifier.send = AsyncMock(return_value=True)
    settings = get_settings()
    monitor = DifyFailureMonitor(store=store, notifier=notifier, settings=settings)

    # Cross threshold → 1 alert.
    for i in range(3):
        await monitor.record_failure(conv_id=i)
    assert notifier.send.await_count == 1

    # First success after alert → recovery alert.
    await monitor.record_success()
    assert notifier.send.await_count == 2
    assert "recovered" in notifier.send.await_args.args[0].lower()

    # Subsequent successes don't re-send.
    await monitor.record_success()
    await monitor.record_success()
    assert notifier.send.await_count == 2


@pytest.mark.asyncio
async def test_record_success_without_prior_alert_is_silent(tmp_path, _short_alert_window):
    store = Store(str(tmp_path / "state.sqlite"))
    notifier = AsyncMock(spec=TelegramNotifier)
    notifier.send = AsyncMock(return_value=True)
    settings = get_settings()
    monitor = DifyFailureMonitor(store=store, notifier=notifier, settings=settings)

    await monitor.record_success()
    assert notifier.send.await_count == 0


# ---------- Integration via webhook ----------------------------------


SECRET = "test-hmac-secret"


def _incoming(content: str, msg_id: int = 1, conv_id: int = 42) -> dict:
    return {
        "event": "message_created",
        "message_type": "incoming",
        "id": msg_id,
        "content": content,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": 100},
        "api_access_token": SECRET,
    }


@respx.mock
def test_webhook_dify_timeouts_trigger_alert(monkeypatch):
    """3 bot_timeouts within the window must fire one Telegram alert."""
    monkeypatch.setenv("DIFY_FAILURE_WINDOW_SEC", "600")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_THRESHOLD", "3")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_COOLDOWN_SEC", "1800")
    get_settings.cache_clear()

    respx.post("http://dify.test/v1/chat-messages").mock(
        side_effect=httpx.TimeoutException("dify is dead")
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        sent: list[str] = []

        async def fake_send(text):
            sent.append(text)
            return True

        client.app.state.telegram.send = fake_send

        import time as _t

        for i in range(3):
            client.post("/chatwoot/webhook", json=_incoming("aa", msg_id=1000 + i))
            _t.sleep(0.2)  # let each debounce flush
        _t.sleep(0.4)

    assert len(sent) == 1
    assert "Dify failing" in sent[0]


@respx.mock
def test_webhook_success_after_alert_sends_recovery(monkeypatch):
    """One bad → one good Dify call: with threshold=1, the first fires
    an alert and the second fires a recovery message."""
    monkeypatch.setenv("DIFY_FAILURE_WINDOW_SEC", "600")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_THRESHOLD", "1")
    monkeypatch.setenv("DIFY_FAILURE_ALERT_COOLDOWN_SEC", "1800")
    get_settings.cache_clear()

    respx.post("http://dify.test/v1/chat-messages").mock(
        side_effect=[
            httpx.TimeoutException("dead"),
            httpx.Response(
                200,
                json={
                    "answer": json.dumps(
                        {"reply": "ok", "escalate": False, "lang": "ru"}
                    ),
                    "conversation_id": "c1",
                },
            ),
        ]
    )
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/messages"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/toggle_status"
    ).mock(return_value=httpx.Response(200, json={}))
    respx.post(
        "http://chatwoot.test/api/v1/accounts/1/conversations/42/labels"
    ).mock(return_value=httpx.Response(200, json={}))

    with TestClient(app) as client:
        sent: list[str] = []

        async def fake_send(text):
            sent.append(text)
            return True

        client.app.state.telegram.send = fake_send

        import time as _t

        client.post("/chatwoot/webhook", json=_incoming("первое", msg_id=2001))
        _t.sleep(0.3)
        client.post("/chatwoot/webhook", json=_incoming("второе", msg_id=2002))
        _t.sleep(0.3)

    assert len(sent) == 2
    assert "Dify failing" in sent[0]
    assert "recovered" in sent[1].lower()
