"""Tests for crash-safe debouncer persistence + startup replay."""

from __future__ import annotations

import asyncio

import pytest

from db import Store
from debouncer import MessageDebouncer


@pytest.fixture(autouse=True)
def _no_app_env():
    """Override the autouse env fixture from conftest.py — unit tests."""
    yield


@pytest.mark.asyncio
async def test_enqueue_persists_to_store(tmp_path):
    store = Store(str(tmp_path / "state.sqlite"))
    calls: list[str] = []

    async def cb(conv_id, contact_id, text):
        calls.append(text)

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb, store=store)
    await deb.enqueue(1, 100, "привет")

    rows = store.load_pending_messages()
    assert len(rows) == 1
    assert rows[0][1] == 1  # conv_id
    assert rows[0][3] == "привет"  # text

    # After successful flush, the row is gone.
    await deb.drain(timeout=1.0)
    assert calls == ["привет"]
    assert store.load_pending_messages() == []


@pytest.mark.asyncio
async def test_replay_after_crash_picks_up_orphan_rows(tmp_path):
    """Simulate a crash: pre-populate pending_messages, then construct a
    fresh debouncer and replay. The orphan rows must flush through cb."""
    db_path = str(tmp_path / "state.sqlite")
    store = Store(db_path)

    # Manually seed orphan rows as if a previous run crashed mid-window.
    store.persist_pending_message(7, 700, "first")
    store.persist_pending_message(7, 700, "second")
    store.persist_pending_message(8, 800, "alone")

    flushed: list[tuple[int, str]] = []

    async def cb(conv_id, contact_id, text):
        flushed.append((conv_id, text))

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb, store=store)
    replayed = await deb.replay_pending()
    assert replayed == 3

    await deb.drain(timeout=1.0)

    # conv 7 gets the burst combined into one flush; conv 8 gets its own.
    assert sorted(flushed) == sorted([(7, "first\nsecond"), (8, "alone")])
    # All rows deleted on successful flush.
    assert store.load_pending_messages() == []


@pytest.mark.asyncio
async def test_failed_flush_leaves_rows_in_store(tmp_path):
    """If the flush callback raises (Dify down, Chatwoot 5xx unrecoverable),
    pending rows must stay in SQLite so the next restart / next enqueue
    can retry them."""
    store = Store(str(tmp_path / "state.sqlite"))

    async def cb(conv_id, contact_id, text):
        raise RuntimeError("simulated downstream failure")

    deb = MessageDebouncer(debounce_ms=20, flush_callback=cb, store=store)
    await deb.enqueue(99, 9900, "сохрани меня")
    await deb.drain(timeout=1.0)

    # Row still present — the next run will pick it up via replay_pending.
    rows = store.load_pending_messages()
    assert len(rows) == 1
    assert rows[0][3] == "сохрани меня"


@pytest.mark.asyncio
async def test_replay_pending_with_empty_store_is_noop(tmp_path):
    store = Store(str(tmp_path / "state.sqlite"))

    async def cb(conv_id, contact_id, text):
        pass

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb, store=store)
    replayed = await deb.replay_pending()
    assert replayed == 0


@pytest.mark.asyncio
async def test_debouncer_without_store_still_works(tmp_path):
    """store=None keeps the original in-memory-only behaviour."""
    calls: list[str] = []

    async def cb(conv_id, contact_id, text):
        calls.append(text)

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb, store=None)
    await deb.enqueue(1, 100, "msg")
    await deb.drain(timeout=1.0)
    assert calls == ["msg"]
