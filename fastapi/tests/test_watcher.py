"""Unit tests for the WhatsApp session watcher state machine."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from config import get_settings
from evolution import EvolutionClient
from notifier import TelegramNotifier
from watcher import WhatsAppSessionWatcher


def _make_settings(monkeypatch: pytest.MonkeyPatch, **overrides: str):
    """Configure env for the watcher and return a Settings instance."""
    monkeypatch.setenv("EVOLUTION_API_KEY", overrides.get("EVOLUTION_API_KEY", "test-evolution-key"))
    monkeypatch.setenv("EVOLUTION_INSTANCE_NAME", overrides.get("EVOLUTION_INSTANCE_NAME", "test-instance"))
    monkeypatch.setenv("WATCHER_ENABLED", overrides.get("WATCHER_ENABLED", "true"))
    monkeypatch.setenv("WATCHER_INTERVAL_SEC", overrides.get("WATCHER_INTERVAL_SEC", "60"))
    monkeypatch.setenv(
        "WATCHER_DEGRADED_THRESHOLD_SEC",
        overrides.get("WATCHER_DEGRADED_THRESHOLD_SEC", "120"),
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", overrides.get("TELEGRAM_BOT_TOKEN", "test-token"))
    monkeypatch.setenv("TELEGRAM_CHAT_ID", overrides.get("TELEGRAM_CHAT_ID", "test-chat"))
    get_settings.cache_clear()
    return get_settings()


def _make_watcher(monkeypatch: pytest.MonkeyPatch, **overrides: str):
    settings = _make_settings(monkeypatch, **overrides)
    evolution = AsyncMock(spec=EvolutionClient)
    notifier = AsyncMock(spec=TelegramNotifier)
    notifier.enabled = True
    watcher = WhatsAppSessionWatcher(evolution=evolution, notifier=notifier, settings=settings)
    return watcher, evolution, notifier


@pytest.mark.asyncio
async def test_open_state_is_quiet(monkeypatch):
    watcher, evolution, notifier = _make_watcher(monkeypatch)
    evolution.get_connection_state.return_value = "open"

    # First call: transition unknown → open.
    result = await watcher.check_once()
    assert result["state"] == "open"
    # Second call (same state, no transition): plain no-op.
    result = await watcher.check_once()
    assert result == {"state": "open", "action": None}

    evolution.restart_instance.assert_not_called()
    notifier.send.assert_not_called()


@pytest.mark.asyncio
async def test_restart_attempted_after_threshold(monkeypatch):
    watcher, evolution, notifier = _make_watcher(
        monkeypatch, WATCHER_DEGRADED_THRESHOLD_SEC="60"
    )
    evolution.get_connection_state.return_value = "close"
    evolution.restart_instance.return_value = True

    # First check — transition unknown→close, state_since=now.
    await watcher.check_once()
    # Backdate so the next tick exceeds the threshold.
    watcher._state_since = datetime.now(timezone.utc) - timedelta(seconds=120)

    result = await watcher.check_once()

    assert result["action"] == "restart_ok"
    evolution.restart_instance.assert_called_once_with("test-instance")
    # Restart attempt alone doesn't alert.
    notifier.send.assert_not_called()


@pytest.mark.asyncio
async def test_alert_fires_when_restart_did_not_recover(monkeypatch):
    watcher, evolution, notifier = _make_watcher(
        monkeypatch, WATCHER_DEGRADED_THRESHOLD_SEC="60"
    )
    evolution.get_connection_state.return_value = "close"
    evolution.restart_instance.return_value = True

    # Bootstrap into the close state, past threshold.
    await watcher.check_once()
    watcher._state_since = datetime.now(timezone.utc) - timedelta(seconds=120)

    # Tick 1: restart attempt (no alert yet).
    await watcher.check_once()
    # Tick 2: still close, restart_attempted=True → alert.
    result = await watcher.check_once()

    assert result["action"] == "alert"
    assert notifier.send.call_count == 1
    sent_text = notifier.send.call_args.args[0]
    assert "degraded" in sent_text.lower()
    assert "test-instance" in sent_text


@pytest.mark.asyncio
async def test_recovery_alert_after_incident(monkeypatch):
    watcher, evolution, notifier = _make_watcher(
        monkeypatch, WATCHER_DEGRADED_THRESHOLD_SEC="60"
    )
    evolution.get_connection_state.return_value = "close"
    evolution.restart_instance.return_value = True

    await watcher.check_once()
    watcher._state_since = datetime.now(timezone.utc) - timedelta(seconds=120)
    await watcher.check_once()  # restart
    await watcher.check_once()  # alert
    assert watcher._alerted is True

    # Now session recovers.
    evolution.get_connection_state.return_value = "open"
    result = await watcher.check_once()

    assert result["state"] == "open"
    assert watcher._alerted is False
    assert watcher._restart_attempted is False
    # Exactly two messages: one degraded alert + one recovery.
    assert notifier.send.call_count == 2
    assert "восстановлена" in notifier.send.call_args.args[0]


@pytest.mark.asyncio
async def test_no_alert_when_below_threshold(monkeypatch):
    watcher, evolution, notifier = _make_watcher(
        monkeypatch, WATCHER_DEGRADED_THRESHOLD_SEC="3600"
    )
    evolution.get_connection_state.return_value = "connecting"

    for _ in range(3):
        await watcher.check_once()

    evolution.restart_instance.assert_not_called()
    notifier.send.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_when_flag_off(monkeypatch):
    watcher, evolution, notifier = _make_watcher(monkeypatch, WATCHER_ENABLED="false")

    watcher.start()
    assert watcher._task is None  # noqa: SLF001 — internal state probe

    evolution.get_connection_state.assert_not_called()
    notifier.send.assert_not_called()


@pytest.mark.asyncio
async def test_unreachable_evolution_treated_as_degraded(monkeypatch):
    import httpx

    watcher, evolution, notifier = _make_watcher(
        monkeypatch, WATCHER_DEGRADED_THRESHOLD_SEC="60"
    )
    # Simulate Evolution being unreachable.
    evolution.get_connection_state.side_effect = httpx.ConnectError("boom")
    evolution.restart_instance.return_value = False

    await watcher.check_once()
    assert watcher._state == "unknown"
    assert watcher._consecutive_errors == 1

    # Backdate state_since to exceed threshold, then re-check.
    watcher._state_since = datetime.now(timezone.utc) - timedelta(seconds=120)
    result = await watcher.check_once()
    # After the threshold we attempt a restart even though probes failed.
    assert result["action"] in ("restart_ok", "restart_failed")
    evolution.restart_instance.assert_called_once_with("test-instance")


@pytest.mark.asyncio
async def test_status_dict_exposes_state(monkeypatch):
    watcher, evolution, _ = _make_watcher(monkeypatch)
    evolution.get_connection_state.return_value = "open"
    await watcher.check_once()

    status = watcher.status
    assert status["state"] == "open"
    assert status["instance"] == "test-instance"
    assert status["enabled"] is True
    assert status["alerted"] is False
    assert status["last_check_at"] is not None
