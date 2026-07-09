"""Unit tests for the StaleConversationCloser sweep."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from config import get_settings
from db import Store
from janitor import StaleConversationCloser, _parse_last_activity


def _conv(conv_id: int, hours_ago: float, status: str = "pending") -> dict:
    """Build a Chatwoot conversation payload with last_activity N hours ago."""
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).timestamp()
    return {"id": conv_id, "status": status, "last_activity_at": int(ts)}


def _build_chatwoot_mock(pending: list[dict], open_: list[dict]) -> AsyncMock:
    """Mock ChatwootClient with paginated list_conversations + toggle_status spy."""
    mock = AsyncMock()

    async def list_conversations(*, status: str, page: int, **kw: Any) -> dict:
        items = pending if status == "pending" else open_
        # Single page per status — tests don't exercise pagination here.
        if page == 1:
            return {"data": {"meta": {}, "payload": items}}
        return {"data": {"meta": {}, "payload": []}}

    mock.list_conversations = AsyncMock(side_effect=list_conversations)
    mock.toggle_status = AsyncMock()
    return mock


def _make_closer(
    monkeypatch: pytest.MonkeyPatch,
    chatwoot: AsyncMock,
    store: Store,
    *,
    hours: int = 12,
    escalated_hours: int = 72,
) -> StaleConversationCloser:
    monkeypatch.setenv("STALE_CONVERSATION_HOURS", str(hours))
    monkeypatch.setenv("STALE_ESCALATED_HOURS", str(escalated_hours))
    get_settings.cache_clear()
    settings = get_settings()
    return StaleConversationCloser(chatwoot=chatwoot, store=store, settings=settings)


@pytest.mark.asyncio
async def test_resolves_only_stale_conversations(tmp_path, monkeypatch):
    chatwoot = _build_chatwoot_mock(
        pending=[
            _conv(101, hours_ago=24),  # stale (>12h)
            _conv(102, hours_ago=2),   # fresh
            _conv(103, hours_ago=36),  # stale
        ],
        open_=[
            _conv(201, hours_ago=8, status="open"),    # fresh (<12h)
            _conv(202, hours_ago=48, status="open"),   # stale
        ],
    )
    store = Store(str(tmp_path / "state.sqlite"))
    closer = _make_closer(monkeypatch, chatwoot, store)

    counters = await closer.run_once()

    assert counters["scanned"] == 5
    assert counters["resolved"] == 3
    assert counters["resolved_escalated"] == 0
    assert counters["errors"] == 0
    # Housekeeping prune keys are also present (zero rows on a fresh DB).
    assert counters["pruned_events"] == 0
    assert counters["pruned_dify_failures"] == 0
    assert counters["pruned_pending"] == 0
    resolved_ids = sorted(call.args[0] for call in chatwoot.toggle_status.call_args_list)
    assert resolved_ids == [101, 103, 202]
    for call in chatwoot.toggle_status.call_args_list:
        assert call.args[1] == "resolved"


@pytest.mark.asyncio
async def test_sweep_prunes_orphan_pending_messages(tmp_path, monkeypatch):
    """Day-old pending_messages rows (failed flushes that no replay
    delivered) are dropped by the housekeeping pass; fresh rows survive."""
    import sqlite3
    import time

    chatwoot = _build_chatwoot_mock(pending=[], open_=[])
    store = Store(str(tmp_path / "state.sqlite"))
    old_id = store.persist_pending_message(1, 10, "застрявшее сообщение")
    fresh_id = store.persist_pending_message(2, 20, "свежее сообщение")
    # Backdate the first row past the 24h orphan cutoff.
    with sqlite3.connect(str(tmp_path / "state.sqlite")) as conn:
        conn.execute(
            "UPDATE pending_messages SET ts = ? WHERE id = ?",
            (time.time() - 2 * 86400, old_id),
        )
        conn.commit()
    closer = _make_closer(monkeypatch, chatwoot, store)

    counters = await closer.run_once()

    assert counters["pruned_pending"] == 1
    remaining = store.load_pending_messages()
    assert [row[0] for row in remaining] == [fresh_id]


@pytest.mark.asyncio
async def test_escalated_conversations_use_longer_threshold(tmp_path, monkeypatch):
    """Conversations marked escalated must survive past stale_conversation_hours
    but resolve once they pass stale_escalated_hours."""
    chatwoot = _build_chatwoot_mock(
        pending=[
            _conv(301, hours_ago=24),   # not escalated, 24h > 12h → resolve
            _conv(302, hours_ago=24),   # escalated, 24h < 72h → keep
            _conv(303, hours_ago=96),   # escalated, 96h > 72h → resolve
        ],
        open_=[],
    )
    store = Store(str(tmp_path / "state.sqlite"))
    store.mark_escalated(302)
    store.mark_escalated(303)

    closer = _make_closer(monkeypatch, chatwoot, store, hours=12, escalated_hours=72)
    counters = await closer.run_once()

    assert counters["scanned"] == 3
    assert counters["resolved"] == 2
    assert counters["resolved_escalated"] == 1
    resolved_ids = sorted(call.args[0] for call in chatwoot.toggle_status.call_args_list)
    assert resolved_ids == [301, 303]


@pytest.mark.asyncio
async def test_preserves_dify_conversation_id_on_close(tmp_path, monkeypatch):
    """clear_escalation must NO LONGER wipe dify_conversation_id — the
    hybrid context loader needs it to decide hot vs warm context on the
    next message."""
    chatwoot = _build_chatwoot_mock(
        pending=[],
        open_=[_conv(555, hours_ago=24, status="open")],
    )
    store = Store(str(tmp_path / "state.sqlite"))
    store.mark_escalated(555)
    store.set_dify_conversation_id(555, "dify-abc")
    # Stamp last_message_at so the hybrid loader has something to age against.
    store.bump_repeat_counter(555, "hi")
    assert store.is_escalated(555) is True
    assert store.get_dify_conversation_id(555) == "dify-abc"
    last_msg_before = store.get_last_message_at(555)
    assert last_msg_before is not None

    closer = _make_closer(monkeypatch, chatwoot, store, hours=12, escalated_hours=12)
    await closer.run_once()

    # Escalation flag cleared, but Dify session id and last_message_at survive.
    assert store.is_escalated(555) is False
    assert store.get_dify_conversation_id(555) == "dify-abc"
    assert store.get_last_message_at(555) == last_msg_before


@pytest.mark.asyncio
async def test_skips_when_no_last_activity(tmp_path, monkeypatch):
    """Conversations with missing/null last_activity_at are left alone."""
    chatwoot = _build_chatwoot_mock(
        pending=[
            {"id": 1, "status": "pending"},  # no last_activity_at at all
            {"id": 2, "status": "pending", "last_activity_at": None},
            {"id": 3, "status": "pending", "last_activity_at": "garbage"},
        ],
        open_=[],
    )
    store = Store(str(tmp_path / "state.sqlite"))
    closer = _make_closer(monkeypatch, chatwoot, store)

    counters = await closer.run_once()

    assert counters["resolved"] == 0
    assert chatwoot.toggle_status.call_count == 0


@pytest.mark.asyncio
async def test_disabled_when_hours_is_zero(tmp_path, monkeypatch):
    """start() is a no-op when STALE_CONVERSATION_HOURS=0."""
    chatwoot = _build_chatwoot_mock(pending=[], open_=[])
    store = Store(str(tmp_path / "state.sqlite"))
    closer = _make_closer(monkeypatch, chatwoot, store, hours=0)

    closer.start()
    assert closer._task is None  # noqa: SLF001 — internal-state probe


def test_parse_last_activity_handles_garbage():
    assert _parse_last_activity({}) is None
    assert _parse_last_activity({"last_activity_at": None}) is None
    assert _parse_last_activity({"last_activity_at": "abc"}) is None
    ts = int(datetime(2026, 5, 1, tzinfo=timezone.utc).timestamp())
    result = _parse_last_activity({"last_activity_at": ts})
    assert result is not None
    assert result.year == 2026 and result.month == 5 and result.day == 1
