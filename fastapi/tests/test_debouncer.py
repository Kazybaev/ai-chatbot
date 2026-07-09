"""Unit tests for MessageDebouncer — independent of FastAPI / HTTP."""

import asyncio

import pytest

from debouncer import MessageDebouncer


@pytest.fixture(autouse=True)
def _no_app_env():
    """Override the autouse env fixture from conftest.py — these tests
    don't need real settings, just the debouncer in isolation."""
    yield


async def test_single_message_flushed_after_window() -> None:
    calls: list[tuple[int, int, str]] = []

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        calls.append((conv_id, contact_id, text))

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb)
    await deb.enqueue(1, 100, "привет")
    await deb.drain(timeout=1.0)

    assert calls == [(1, 100, "привет")]


async def test_burst_within_window_is_joined() -> None:
    calls: list[str] = []

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        calls.append(text)

    deb = MessageDebouncer(debounce_ms=50, flush_callback=cb)
    await deb.enqueue(1, 100, "привет")
    await asyncio.sleep(0.01)
    await deb.enqueue(1, 100, "у меня вопрос")
    await asyncio.sleep(0.01)
    await deb.enqueue(1, 100, "как восстановить логин")
    await deb.drain(timeout=1.0)

    assert calls == ["привет\nу меня вопрос\nкак восстановить логин"]


async def test_separate_windows_flush_separately() -> None:
    calls: list[str] = []

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        calls.append(text)

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb)
    await deb.enqueue(1, 100, "first")
    await asyncio.sleep(0.1)  # well past the window
    await deb.enqueue(1, 100, "second")
    await deb.drain(timeout=1.0)

    assert calls == ["first", "second"]


async def test_different_conversations_dont_mix() -> None:
    calls: list[tuple[int, str]] = []

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        calls.append((conv_id, text))

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb)
    await deb.enqueue(1, 100, "from-alice")
    await deb.enqueue(2, 200, "from-bob")
    await deb.drain(timeout=1.0)

    assert sorted(calls) == [(1, "from-alice"), (2, "from-bob")]


async def test_new_message_during_flush_cancels_and_rejoins() -> None:
    """If a new message arrives while the flush callback is awaiting Dify,
    the in-flight call is cancelled and the original message is rejoined
    with the new one for the next flush."""
    seen: list[str] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        started.set()
        try:
            # Block here so we're "in flight" when the second message arrives.
            await release.wait()
        except asyncio.CancelledError:
            seen.append(f"CANCELLED:{text}")
            raise
        seen.append(text)

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb)
    await deb.enqueue(1, 100, "first")
    await asyncio.wait_for(started.wait(), timeout=1.0)
    # Second message arrives while flush is blocked — should cancel it.
    await deb.enqueue(1, 100, "second")
    # Now allow the new flush (which will run after the window) to proceed.
    release.set()
    await deb.drain(timeout=1.0)

    # We expect the original to have been cancelled, then a fresh combined flush.
    assert "CANCELLED:first" in seen
    assert "first\nsecond" in seen


async def test_shutdown_cancels_everything() -> None:
    calls: list[str] = []

    async def cb(conv_id: int, contact_id: int, text: str) -> None:
        await asyncio.sleep(1.0)
        calls.append(text)

    deb = MessageDebouncer(debounce_ms=30, flush_callback=cb)
    await deb.enqueue(1, 100, "msg")
    await asyncio.sleep(0.05)  # let the flush start
    await deb.shutdown()
    # Give any cancellations a tick to propagate.
    await asyncio.sleep(0.05)

    assert calls == []
