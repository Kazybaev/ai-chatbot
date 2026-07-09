"""Per-conversation message debouncer.

Holds incoming user messages for a short window and joins them with
newlines before calling the downstream flush callback. If a new message
arrives while the previous flush is still running (typically waiting on
Dify), the in-flight call is cancelled and its messages are re-queued
so the next flush sends them together with the new one.

Concurrency model: one asyncio.Lock guards the buffer dict. Per-state
tasks (timer + flush) run outside the lock.

Crash safety: every enqueued message is also persisted to SQLite (via
the optional `store`). Rows are deleted only when the flush callback
returns successfully. On app startup, `replay_pending()` reloads any
orphan rows so a container restart inside the debounce window doesn't
swallow the user's message.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from config import SERVICE_NAME
from db import Store

logger = logging.getLogger(f"{SERVICE_NAME}.debouncer")

FlushCallback = Callable[[int, int, str], Awaitable[None]]


@dataclass
class _PendingItem:
    row_id: int  # primary key in pending_messages; 0 when persistence is off
    text: str


@dataclass
class _BufferState:
    conv_id: int
    contact_id: int
    items: list[_PendingItem] = field(default_factory=list)
    timer_task: Optional[asyncio.Task] = None
    flush_task: Optional[asyncio.Task] = None


class MessageDebouncer:
    def __init__(
        self,
        *,
        debounce_ms: int,
        flush_callback: FlushCallback,
        store: Optional[Store] = None,
    ) -> None:
        self._wait = max(0.0, debounce_ms / 1000.0)
        self._flush_cb = flush_callback
        self._store = store
        self._buffers: dict[int, _BufferState] = {}
        self._lock = asyncio.Lock()

    async def enqueue(self, conv_id: int, contact_id: int, text: str) -> None:
        # Persist BEFORE acquiring the lock — sqlite I/O is sync but fast,
        # and we want the row durable before any concurrent flush could
        # observe stale state.
        row_id = (
            self._store.persist_pending_message(conv_id, contact_id, text)
            if self._store is not None
            else 0
        )
        async with self._lock:
            state = self._buffers.get(conv_id)
            if state is None:
                state = _BufferState(conv_id=conv_id, contact_id=contact_id)
                self._buffers[conv_id] = state
            state.contact_id = contact_id
            state.items.append(_PendingItem(row_id=row_id, text=text))
            if state.timer_task and not state.timer_task.done():
                state.timer_task.cancel()
            if state.flush_task and not state.flush_task.done():
                logger.info(
                    "new message during flush — cancelling in-flight call",
                    extra={"conv_id": conv_id},
                )
                state.flush_task.cancel()
                state.flush_task = None
            state.timer_task = asyncio.create_task(self._wait_then_flush(conv_id))

    async def replay_pending(self) -> int:
        """Re-queue any pending rows left behind by a previous run.

        Groups orphan rows by conv_id and schedules a flush for each
        group, preserving in-memory state so the existing cancel-on-new-
        message machinery still works. Returns the number of rows
        replayed (for logging). Safe to call multiple times; rows
        already in the in-memory buffer are skipped.
        """
        if self._store is None:
            return 0
        rows = self._store.load_pending_messages()
        if not rows:
            return 0
        replayed = 0
        async with self._lock:
            seen_rows: set[int] = {
                item.row_id
                for state in self._buffers.values()
                for item in state.items
            }
            for row_id, conv_id, contact_id, text in rows:
                if row_id in seen_rows:
                    continue
                state = self._buffers.get(conv_id)
                if state is None:
                    state = _BufferState(conv_id=conv_id, contact_id=contact_id)
                    self._buffers[conv_id] = state
                state.contact_id = contact_id
                state.items.append(_PendingItem(row_id=row_id, text=text))
                replayed += 1
            # One timer per conv_id, scheduled after the lock is released
            # below by gathering distinct conv_ids that have items but no
            # active timer yet.
            to_arm = [
                cid
                for cid, state in self._buffers.items()
                if state.items and (state.timer_task is None or state.timer_task.done())
            ]
            for cid in to_arm:
                self._buffers[cid].timer_task = asyncio.create_task(
                    self._wait_then_flush(cid)
                )
        return replayed

    async def _wait_then_flush(self, conv_id: int) -> None:
        try:
            await asyncio.sleep(self._wait)
        except asyncio.CancelledError:
            return
        async with self._lock:
            state = self._buffers.get(conv_id)
            if state is None or not state.items:
                return
            snapshot = list(state.items)
            state.items.clear()
            combined = "\n".join(item.text for item in snapshot)
            contact_id = state.contact_id
            state.flush_task = asyncio.create_task(
                self._run_flush(conv_id, contact_id, combined, snapshot, state)
            )

    async def _run_flush(
        self,
        conv_id: int,
        contact_id: int,
        combined: str,
        snapshot: list[_PendingItem],
        state: _BufferState,
    ) -> None:
        try:
            await self._flush_cb(conv_id, contact_id, combined)
        except asyncio.CancelledError:
            # Push the snapshot back so the next flush includes these
            # messages alongside whatever new ones triggered the cancel.
            # SQLite rows stay put; they'll be deleted on the next
            # successful flush.
            async with self._lock:
                state.items = snapshot + state.items
            logger.info(
                "flush cancelled — messages re-queued",
                extra={"conv_id": conv_id, "requeued": len(snapshot)},
            )
            raise
        except Exception:
            # Flush failed for an unexpected reason — leave rows in
            # SQLite so the next restart or next enqueue retries them.
            logger.exception("flush callback failed", extra={"conv_id": conv_id})
            return

        # Successful delivery — drop the persisted rows.
        if self._store is not None:
            row_ids = [item.row_id for item in snapshot if item.row_id]
            if row_ids:
                self._store.delete_pending_messages(row_ids)

    async def drain(self, timeout: Optional[float] = None) -> None:
        """Wait for all pending timers and flushes to finish.

        Used by tests and graceful shutdown. Does not cancel anything;
        if a timer fires during the drain, its flush is awaited too.
        """
        while True:
            async with self._lock:
                tasks = [
                    t
                    for state in self._buffers.values()
                    for t in (state.timer_task, state.flush_task)
                    if t is not None and not t.done()
                ]
            if not tasks:
                return
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True), timeout=timeout
                )
            except asyncio.TimeoutError:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                return

    async def shutdown(self) -> None:
        """Cancel all pending work immediately. Use on app shutdown."""
        async with self._lock:
            for state in self._buffers.values():
                if state.timer_task and not state.timer_task.done():
                    state.timer_task.cancel()
                if state.flush_task and not state.flush_task.done():
                    state.flush_task.cancel()
            self._buffers.clear()
