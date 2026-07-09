"""Tiny Telegram bot-API notifier.

Used by the WhatsApp session watcher (and reusable by anything else that
wants to ping the on-call chat). No-ops silently when token or chat_id
are empty, so dev installs without Telegram set up don't fail.
"""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from config import SERVICE_NAME

logger = logging.getLogger(f"{SERVICE_NAME}.notifier")


class TelegramNotifier:
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        client: Optional[httpx.AsyncClient] = None,
        timeout: int = 10,
    ) -> None:
        self._token = (bot_token or "").strip()
        self._chat_id = (chat_id or "").strip()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout)

    @property
    def enabled(self) -> bool:
        return bool(self._token and self._chat_id)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def send(self, text: str) -> bool:
        """Send a message. Returns True on success, False otherwise."""
        if not self.enabled:
            logger.debug("telegram notifier disabled — message dropped", extra={"text": text[:200]})
            return False
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        try:
            resp = await self._client.post(
                url,
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            if resp.status_code == 200:
                return True
            logger.warning(
                "telegram send failed",
                extra={"status_code": resp.status_code, "body": resp.text[:300]},
            )
            return False
        except httpx.HTTPError as exc:
            logger.warning(
                "telegram transport error",
                extra={"error_type": type(exc).__name__, "error": str(exc)},
            )
            return False
