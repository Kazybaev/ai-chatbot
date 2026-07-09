"""Hourly sweep that auto-resolves stale conversations.

A conversation is "stale" when it has had no activity (incoming or
outgoing message) for longer than its threshold. The janitor wakes
every `janitor_interval_minutes` minutes and:

  * lists `pending` and `open` conversations from Chatwoot,
  * for each conversation whose `last_activity_at` is older than the
    applicable threshold, calls `toggle_status(conv_id, "resolved")`,
  * clears the local escalation flag from `state.sqlite` (but
    preserves `dify_conversation_id` and `last_message_at`, so the
    hybrid context loader can decide on the next message whether to
    reuse the Dify session, inject Chatwoot history, or start fresh).

Two thresholds, picked per-conversation by reading the local
`escalated_at` flag:

  * `stale_conversation_hours` (default 12): conversations the bot is
    still handling. Short — these are "the bot answered, customer
    didn't reply" tails that just clutter the operator inbox.
  * `stale_escalated_hours` (default 72): conversations already handed
    to an operator. Longer — protects Friday escalations against an
    operator who can't respond until Monday.

Disabled by setting `STALE_CONVERSATION_HOURS=0`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

import httpx

from chatwoot import ChatwootClient
from config import SERVICE_NAME, Settings
from db import Store

logger = logging.getLogger(f"{SERVICE_NAME}.janitor")


class StaleConversationCloser:
    def __init__(
        self,
        *,
        chatwoot: ChatwootClient,
        store: Store,
        settings: Settings,
    ) -> None:
        self._chatwoot = chatwoot
        self._store = store
        self._settings = settings
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        """Start the hourly loop as a background task. No-op if disabled."""
        if self._settings.stale_conversation_hours <= 0:
            logger.info("janitor disabled (stale_conversation_hours=0)")
            return
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _loop(self) -> None:
        interval_sec = max(60, self._settings.janitor_interval_minutes * 60)
        while not self._stop_event.is_set():
            logger.info(
                "janitor sleeping",
                extra={"interval_sec": interval_sec},
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
                return  # stop_event set → exit cleanly
            except asyncio.TimeoutError:
                pass
            try:
                await self.run_once()
            except Exception:
                # Never let a transient failure kill the loop — log and
                # try again next interval.
                logger.exception("janitor sweep failed")

    async def run_once(self) -> dict:
        """One sweep pass. Returns counters for logging/tests."""
        now_utc = datetime.now(timezone.utc)
        threshold_normal = now_utc - timedelta(
            hours=self._settings.stale_conversation_hours
        )
        threshold_escalated = now_utc - timedelta(
            hours=self._settings.stale_escalated_hours
        )
        counters = {
            "scanned": 0,
            "resolved": 0,
            "resolved_escalated": 0,
            "errors": 0,
        }
        logger.info(
            "janitor sweep starting",
            extra={
                "threshold_normal_utc": threshold_normal.isoformat(),
                "threshold_escalated_utc": threshold_escalated.isoformat(),
            },
        )

        for status in ("pending", "open"):
            async for conv in self._iter_conversations(status):
                counters["scanned"] += 1
                conv_id = conv.get("id")
                last_activity = _parse_last_activity(conv)
                if conv_id is None or last_activity is None:
                    continue
                escalated = self._store.is_escalated(conv_id)
                threshold = threshold_escalated if escalated else threshold_normal
                if last_activity >= threshold:
                    continue
                try:
                    await self._chatwoot.toggle_status(conv_id, "resolved")
                    self._store.clear_escalation(conv_id)
                    counters["resolved"] += 1
                    if escalated:
                        counters["resolved_escalated"] += 1
                    logger.info(
                        "auto-resolved stale conversation",
                        extra={
                            "conv_id": conv_id,
                            "prior_status": status,
                            "was_escalated": escalated,
                            "last_activity_utc": last_activity.isoformat(),
                        },
                    )
                except httpx.HTTPError as exc:
                    counters["errors"] += 1
                    logger.warning(
                        "failed to auto-resolve",
                        extra={
                            "conv_id": conv_id,
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        },
                    )

        # Prune SQLite housekeeping tables that grow over time. All three
        # tables have indexed `ts` columns so the DELETE is cheap. Old
        # processed_events past 7 days can't possibly dedup a webhook
        # (Chatwoot retries within seconds); old dify_failure_log rows
        # past 24h are well outside any plausible alert window; pending
        # debounce rows past 24h are orphans no replay should resend.
        try:
            pruned_events = self._store.prune_processed_events(7 * 86400)
            pruned_failures = self._store.prune_dify_failures(86400)
            pruned_pending = self._store.prune_pending_messages(86400)
            counters["pruned_events"] = pruned_events
            counters["pruned_dify_failures"] = pruned_failures
            counters["pruned_pending"] = pruned_pending
        except Exception:
            logger.exception("janitor housekeeping prune failed")

        logger.info("janitor sweep done", extra=counters)
        return counters

    async def _iter_conversations(self, status: str) -> Iterable[dict]:
        """Async generator over every conversation in a status, paginated.

        Chatwoot's `assignee_type=me` filter defaults to the API token's
        user, which means agent-bot-only conversations get hidden. We
        iterate `unassigned` (no operator picked up yet) AND `assigned`
        (operator owns it but the chat went silent) to cover both.
        Seen conversation ids are de-duplicated.
        """
        seen: set[int] = set()
        for assignee_type in ("unassigned", "assigned"):
            page = 1
            while True:
                data = await self._chatwoot.list_conversations(
                    status=status, page=page, assignee_type=assignee_type
                )
                payload = (data.get("data") or {}).get("payload") or []
                if not payload:
                    break
                for conv in payload:
                    cid = conv.get("id")
                    if cid is None or cid in seen:
                        continue
                    seen.add(cid)
                    yield conv
                # Chatwoot returns 25 per page; a short page means we're done.
                if len(payload) < 25:
                    break
                page += 1


def _parse_last_activity(conv: dict) -> Optional[datetime]:
    """Read Chatwoot's last_activity_at (epoch seconds, UTC) safely."""
    ts = conv.get("last_activity_at")
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc)
    except (TypeError, ValueError):
        return None
