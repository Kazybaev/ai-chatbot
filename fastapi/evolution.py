"""Minimal async client for Evolution API endpoints we need at runtime.

Only the operations the WhatsApp session watcher uses live here:
  * `get_connection_state(instance)` — current link state
  * `restart_instance(instance)`     — kick a stuck instance back to life

Both endpoints are authenticated by the global `apikey` header (Evolution's
`AUTHENTICATION_API_KEY`).
"""

from __future__ import annotations

from typing import Optional

import httpx


class EvolutionClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 15) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"apikey": api_key, "Content-Type": "application/json"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_connection_state(self, instance: str) -> Optional[str]:
        """Return Evolution's reported state for the instance.

        Known values: ``open`` (linked, healthy), ``connecting`` (handshake
        in progress), ``close`` (session dead). Returns ``None`` when the
        API itself is unreachable or returns a non-2xx response — callers
        treat that the same as "not open".
        """
        resp = await self._client.get(f"{self._base}/instance/connectionState/{instance}")
        resp.raise_for_status()
        data = resp.json()
        # Evolution v2 wraps the state in `instance.state`; older variants
        # sometimes return `state` at the top level.
        if isinstance(data, dict):
            inst = data.get("instance")
            if isinstance(inst, dict) and "state" in inst:
                return inst.get("state")
            if "state" in data:
                return data.get("state")
        return None

    async def restart_instance(self, instance: str) -> bool:
        """POST /instance/restart/{instance}. Returns True on 2xx."""
        resp = await self._client.post(f"{self._base}/instance/restart/{instance}")
        return 200 <= resp.status_code < 300

    async def send_presence(
        self,
        instance: str,
        number: str,
        presence: str = "composing",
        delay_ms: int = 3000,
    ) -> bool:
        """Push a presence update (typing indicator) to a WhatsApp contact.

        `number` must be a WhatsApp-resolvable identifier — Evolution
        accepts either the bare digits ("996700000000") or the JID form
        ("...@s.whatsapp.net"). Numbers that aren't paired contacts
        return HTTP 400 with an opaque error; we swallow that and return
        False so the caller can treat presence as best-effort.

        Presence values: composing | recording | paused | available |
        unavailable. `delay_ms` is the duration in milliseconds before
        the presence auto-clears on the WhatsApp side.
        """
        try:
            resp = await self._client.post(
                f"{self._base}/chat/sendPresence/{instance}",
                json={"number": number, "presence": presence, "delay": delay_ms},
            )
        except httpx.HTTPError:
            return False
        return 200 <= resp.status_code < 300
