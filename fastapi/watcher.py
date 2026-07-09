"""WhatsApp session watcher — auto-heal + alert for Evolution instance.

Polls Evolution's `connectionState` on a fixed cadence. State machine:

  open                → healthy. If we previously alerted, send recovery alert.
  connecting / close  → degraded. After `degraded_threshold_sec` of being
                        stuck off-`open`, fire ONE restart attempt. If the
                        next poll still shows degraded, send a Telegram
                        alert. The alert is sent at most once per incident
                        (cleared on return to `open`).

Why both auto-restart AND alert?  Most "session went dark" cases are
transient — Evolution lost its websocket and just needs `/instance/restart`
to reconnect. We try that first so we don't wake the on-call for blips.
If the restart doesn't recover the session within one more poll interval,
the issue is real (linked-device expired, abuse heuristic, phone offline
>14d, etc.) and a human has to re-pair (see the deployment runbook).

Disable by setting `WATCHER_ENABLED=false`. The watcher is also a no-op
when the Telegram notifier is disabled AND auto-restart is off — but as
long as restart is enabled, the watcher runs even without alerts, just
silently in the logs.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx

from config import SERVICE_NAME, Settings
from evolution import EvolutionClient
from notifier import TelegramNotifier

logger = logging.getLogger(f"{SERVICE_NAME}.watcher")


class WhatsAppSessionWatcher:
    def __init__(
        self,
        *,
        evolution: EvolutionClient,
        notifier: TelegramNotifier,
        settings: Settings,
    ) -> None:
        self._evolution = evolution
        self._notifier = notifier
        self._settings = settings
        self._instance = settings.evolution_instance_name
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

        # State machine fields, exposed via /health.
        self._state: str = "unknown"
        self._state_since: datetime = datetime.now(timezone.utc)
        self._restart_attempted: bool = False
        self._alerted: bool = False
        self._last_check_at: Optional[datetime] = None
        self._consecutive_errors: int = 0

    @property
    def status(self) -> dict:
        return {
            "enabled": self._settings.watcher_enabled,
            "instance": self._instance,
            "state": self._state,
            "state_since": self._state_since.isoformat(),
            "restart_attempted": self._restart_attempted,
            "alerted": self._alerted,
            "last_check_at": self._last_check_at.isoformat() if self._last_check_at else None,
            "consecutive_errors": self._consecutive_errors,
        }

    def start(self) -> None:
        if not self._settings.watcher_enabled:
            logger.info("watcher disabled (WATCHER_ENABLED=false)")
            return
        if not self._settings.evolution_api_key:
            logger.warning("watcher: EVOLUTION_API_KEY is empty — skipping")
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
        # Stagger first check by a few seconds so the rest of the app is up.
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=5)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            try:
                await self.check_once()
            except Exception:
                logger.exception("watcher tick failed")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.watcher_interval_sec,
                )
                return  # stop_event set → exit cleanly
            except asyncio.TimeoutError:
                continue

    async def check_once(self) -> dict:
        """One poll cycle. Returns counters/decision for tests + logging."""
        now = datetime.now(timezone.utc)
        self._last_check_at = now

        try:
            state = await self._evolution.get_connection_state(self._instance) or "unknown"
            self._consecutive_errors = 0
        except httpx.HTTPError as exc:
            self._consecutive_errors += 1
            logger.warning(
                "watcher: state probe failed",
                extra={
                    "instance": self._instance,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "consecutive_errors": self._consecutive_errors,
                },
            )
            # Evolution unreachable — alert once if it persists. Treat
            # state as 'unknown' so degraded path takes over.
            state = "unknown"

        action: Optional[str] = None
        if state != self._state:
            prev = self._state
            self._state = state
            self._state_since = now
            logger.info(
                "watcher: state transition",
                extra={"instance": self._instance, "from": prev, "to": state},
            )
            if state == "open" and self._alerted:
                await self._notifier.send(
                    f"✅ WhatsApp session восстановлена (instance={self._instance}, state={state})"
                )
                logger.info("watcher: recovery alert sent", extra={"instance": self._instance})
            if state == "open":
                # Clear incident.
                self._alerted = False
                self._restart_attempted = False
            return {"state": state, "action": "transition"}

        if state == "open":
            return {"state": state, "action": None}

        degraded_for = (now - self._state_since).total_seconds()
        threshold = self._settings.watcher_degraded_threshold_sec

        if degraded_for < threshold:
            return {"state": state, "degraded_for": degraded_for, "action": None}

        if not self._restart_attempted:
            logger.warning(
                "watcher: degraded past threshold — attempting restart",
                extra={
                    "instance": self._instance,
                    "state": state,
                    "degraded_for_sec": int(degraded_for),
                },
            )
            try:
                ok = await self._evolution.restart_instance(self._instance)
            except httpx.HTTPError as exc:
                ok = False
                logger.warning(
                    "watcher: restart request failed",
                    extra={
                        "instance": self._instance,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
            self._restart_attempted = True
            action = "restart_ok" if ok else "restart_failed"
            return {"state": state, "degraded_for": degraded_for, "action": action}

        if not self._alerted:
            text = (
                f"⚠️ WhatsApp session degraded\n"
                f"instance: {self._instance}\n"
                f"state: {state}\n"
                f"degraded for: {int(degraded_for)}s\n"
                f"restart attempted: yes (didn't recover)\n"
                f"action: re-pair the device (see deployment runbook)"
            )
            await self._notifier.send(text)
            self._alerted = True
            logger.warning(
                "watcher: alert sent",
                extra={
                    "instance": self._instance,
                    "state": state,
                    "degraded_for_sec": int(degraded_for),
                },
            )
            action = "alert"

        return {"state": state, "degraded_for": degraded_for, "action": action}
