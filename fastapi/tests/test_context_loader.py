"""Tests for the hybrid Dify-context loader (hot / warm / cold tiers)."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import httpx
import pytest

from chatwoot import ChatwootClient
from config import get_settings
from db import Store
from main import _format_history_prefix, _load_dify_context


def _set_last_message_at(store: Store, conv_id: int, ts: float) -> None:
    """Backdate last_message_at directly so age tiers fire deterministically."""
    import sqlite3

    # Match the path the Store was opened on.
    with sqlite3.connect(store._path) as conn:  # noqa: SLF001
        conn.execute(
            "UPDATE conversation_map SET last_message_at = ? WHERE chatwoot_conversation_id = ?",
            (ts, conv_id),
        )
        conn.commit()


# ---------- _format_history_prefix --------------------------------------


def test_format_history_prefix_filters_and_labels():
    msgs = [
        {"id": 1, "content": "первый", "message_type": 0, "private": False},
        {"id": 2, "content": "ответ", "message_type": 1, "private": False},
        {"id": 3, "content": "private note", "message_type": 1, "private": True},  # dropped
        {"id": 4, "content": "system activity", "message_type": 2, "private": False},  # dropped
        {"id": 5, "content": "", "message_type": 0, "private": False},  # dropped (empty)
        {"id": 6, "content": "второй вопрос", "message_type": 0, "private": False},
    ]
    out = _format_history_prefix(msgs, limit=10)
    assert "[Контекст из предыдущего обращения]" in out
    assert "Клиент: первый" in out
    assert "Ассистент: ответ" in out
    assert "Клиент: второй вопрос" in out
    assert "private note" not in out
    assert "system activity" not in out
    assert out.endswith("[Текущий вопрос]\n")


def test_format_history_prefix_respects_limit():
    msgs = [
        {"id": i, "content": f"msg{i}", "message_type": 0, "private": False}
        for i in range(10)
    ]
    out = _format_history_prefix(msgs, limit=3)
    # Only the last 3 customer messages survive.
    assert "msg7" in out
    assert "msg8" in out
    assert "msg9" in out
    assert "msg0" not in out
    assert "msg6" not in out


def test_format_history_prefix_sorts_newest_first_input():
    """Some Chatwoot versions return messages newest-first. The prefix
    must still read oldest→newest and the limit must keep the most
    RECENT turns, not the oldest."""
    msgs = [
        {"id": 3, "content": "третий", "message_type": 0, "private": False, "created_at": 300},
        {"id": 2, "content": "второй", "message_type": 1, "private": False, "created_at": 200},
        {"id": 1, "content": "первый", "message_type": 0, "private": False, "created_at": 100},
    ]
    out = _format_history_prefix(msgs, limit=2)
    # The oldest message falls outside the limit…
    assert "первый" not in out
    # …and the survivors are in chronological order.
    assert out.index("второй") < out.index("третий")


def test_format_history_prefix_keeps_order_without_created_at():
    """No created_at anywhere → stable sort preserves incoming order."""
    msgs = [
        {"id": 1, "content": "раз", "message_type": 0, "private": False},
        {"id": 2, "content": "два", "message_type": 1, "private": False},
    ]
    out = _format_history_prefix(msgs, limit=5)
    assert out.index("раз") < out.index("два")


def test_format_history_prefix_empty_when_no_valid_messages():
    msgs = [
        {"id": 1, "content": "", "message_type": 0, "private": False},
        {"id": 2, "content": "x", "message_type": 2, "private": False},  # activity
    ]
    assert _format_history_prefix(msgs, limit=5) == ""


# ---------- _load_dify_context tiers ------------------------------------


@pytest.mark.asyncio
async def test_hot_path_reuses_dify_conv_id(tmp_path):
    store = Store(str(tmp_path / "state.sqlite"))
    store.set_dify_conversation_id(42, "dify-hot")
    store.bump_repeat_counter(42, "hi")
    # last_message_at = now → within hot window for any reasonable setting.

    settings = get_settings()
    chatwoot = AsyncMock(spec=ChatwootClient)

    dify_conv_id, prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=42
    )

    assert dify_conv_id == "dify-hot"
    assert prefix == ""
    # No history fetch on the hot path.
    chatwoot.list_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_warm_path_injects_history_and_drops_dify_conv_id(tmp_path, monkeypatch):
    monkeypatch.setenv("DIFY_SESSION_RETENTION_HOURS", "24")
    monkeypatch.setenv("DIFY_HISTORY_MAX_AGE_DAYS", "30")
    monkeypatch.setenv("DIFY_HISTORY_MESSAGE_COUNT", "4")
    get_settings.cache_clear()

    store = Store(str(tmp_path / "state.sqlite"))
    store.set_dify_conversation_id(42, "dify-warm")
    store.bump_repeat_counter(42, "old question")
    # Backdate to 3 days ago → outside hot (24h), inside warm (30d).
    _set_last_message_at(store, 42, time.time() - 3 * 86400)

    settings = get_settings()
    chatwoot = AsyncMock(spec=ChatwootClient)
    chatwoot.list_messages = AsyncMock(
        return_value=[
            {"id": 1, "content": "первый вопрос", "message_type": 0, "private": False},
            {"id": 2, "content": "первый ответ", "message_type": 1, "private": False},
        ]
    )

    dify_conv_id, prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=42
    )

    # Fresh Dify session…
    assert dify_conv_id is None
    # …but the prior turns get injected.
    assert "Клиент: первый вопрос" in prefix
    assert "Ассистент: первый ответ" in prefix
    chatwoot.list_messages.assert_awaited_once_with(42)


@pytest.mark.asyncio
async def test_cold_path_resets_completely(tmp_path, monkeypatch):
    monkeypatch.setenv("DIFY_HISTORY_MAX_AGE_DAYS", "30")
    get_settings.cache_clear()

    store = Store(str(tmp_path / "state.sqlite"))
    store.set_dify_conversation_id(42, "dify-cold")
    store.bump_repeat_counter(42, "ancient")
    # 60 days ago → past warm window.
    _set_last_message_at(store, 42, time.time() - 60 * 86400)

    settings = get_settings()
    chatwoot = AsyncMock(spec=ChatwootClient)

    dify_conv_id, prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=42
    )

    assert dify_conv_id is None
    assert prefix == ""
    chatwoot.list_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_ever_message_returns_clean_state(tmp_path):
    """No last_message_at row → treated as hot (first contact)."""
    store = Store(str(tmp_path / "state.sqlite"))
    settings = get_settings()
    chatwoot = AsyncMock(spec=ChatwootClient)

    dify_conv_id, prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=999
    )

    assert dify_conv_id is None
    assert prefix == ""
    chatwoot.list_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_warm_path_history_fetch_failure_falls_back(tmp_path, monkeypatch):
    """If Chatwoot history fetch raises, we drop dify_conv_id but skip prefix."""
    monkeypatch.setenv("DIFY_SESSION_RETENTION_HOURS", "24")
    monkeypatch.setenv("DIFY_HISTORY_MAX_AGE_DAYS", "30")
    get_settings.cache_clear()

    store = Store(str(tmp_path / "state.sqlite"))
    store.set_dify_conversation_id(42, "dify-warm")
    store.bump_repeat_counter(42, "old question")
    _set_last_message_at(store, 42, time.time() - 3 * 86400)

    settings = get_settings()
    chatwoot = AsyncMock(spec=ChatwootClient)
    chatwoot.list_messages = AsyncMock(side_effect=httpx.ConnectError("nope"))

    dify_conv_id, prefix = await _load_dify_context(
        settings=settings, store=store, chatwoot=chatwoot, conv_id=42
    )

    assert dify_conv_id is None
    assert prefix == ""
