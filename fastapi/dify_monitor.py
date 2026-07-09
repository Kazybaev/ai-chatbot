"""Dify-down detector + Telegram alert.

Every Dify failure that lands the bot in `_escalate(reason="bot_timeout")`
gets recorded in a sliding-window SQLite log. When the count crosses
`dify_failure_alert_threshold` within `dify_failure_window_sec`, one
Telegram alert is fired and further alerts are suppressed for
`dify_failure_alert_cooldown_sec` so on-call doesn't get spammed during
an extended outage.

A recovery alert is fired the next time a Dify call succeeds after we
alerted — gives ops a clean "open / closed" signal in Telegram instead
of having to read the logs to know it's over.

The monitor itself does not touch Dify; it's a passive observer of
`record_failure` / `record_success` calls placed at the right points in
the message-processing pipeline (see `main.py`).
"""

from __future__ import annotations

import asyncio
import logging
import time

from config import SERVICE_NAME, Settings
from db import Store
from notifier import TelegramNotifier

logger = logging.getLogger(f"{SERVICE_NAME}.dify_monitor")


class DifyFailureMonitor:
    def __init__(
        self,
        *,
        store: Store,
        notifier: TelegramNotifier,
        settings: Settings,
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._settings = settings
        # In-process cooldown bookkeeping. After a container restart this
        # resets to "no recent alert", so an outage that straddles a
        # restart may re-alert once — acceptable (and arguably useful:
        # the new process has no idea ops have already been paged).
        self._last_alert_ts: float = 0.0
        self._alert_active: bool = False
        self._lock = asyncio.Lock()

    async def record_failure(self, conv_id: int) -> None:
        """Log one Dify failure. Fires a Telegram alert if threshold
        crossed and we're outside cooldown."""
        self._store.record_dify_failure()
        count = self._store.count_recent_dify_failures(
            self._settings.dify_failure_window_sec
        )
        if count < self._settings.dify_failure_alert_threshold:
            return

        now = time.time()
        async with self._lock:
            if now - self._last_alert_ts < self._settings.dify_failure_alert_cooldown_sec:
                return
            self._last_alert_ts = now
            self._alert_active = True

        text = (
            f"⚠️ Dify failing: {count} bot_timeout escalations in last "
            f"{self._settings.dify_failure_window_sec}s. Bot is handing every "
            f"message to operators. Latest failed conv: {conv_id}."
        )
        ok = await self._notifier.send(text)
        logger.warning(
            "dify-down alert dispatched",
            extra={"count": count, "telegram_ok": ok, "conv_id": conv_id},
        )

    async def record_success(self) -> None:
        """Note a successful Dify reply. If we previously alerted that
        Dify is down, fire a recovery alert (once) so ops see the
        outage close in Telegram."""
        if not self._alert_active:
            return
        async with self._lock:
            if not self._alert_active:
                return
            self._alert_active = False
            self._last_alert_ts = 0.0
        ok = await self._notifier.send(
            "✅ Dify recovered: bot is processing messages normally again."
        )
        logger.info("dify recovery alert dispatched", extra={"telegram_ok": ok})
