import asyncio
import logging
from typing import Any, Optional

import httpx

from config import SERVICE_NAME

logger = logging.getLogger(f"{SERVICE_NAME}.chatwoot")

# Retry policy for transient Chatwoot failures.
#
# We retry on:
#   * httpx transport errors (connection reset, DNS, timeout) — Chatwoot
#     can be mid-redeploy or its load-balancer can drop the first SYN.
#   * HTTP 5xx — Chatwoot's Rails layer occasionally returns 500/502 when
#     its Postgres has a stop-the-world checkpoint.
#
# We do NOT retry on 4xx — those are our bug (bad payload, missing token,
# resolved conversation), retrying just papers over the real issue.
DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BASE_DELAY = 0.5  # seconds; doubled each attempt (0.5s → 1.0s)


class ChatwootClient:
    def __init__(
        self,
        base_url: str,
        account_id: int,
        api_token: str,
        timeout: int = 30,
        retry_attempts: int = DEFAULT_RETRY_ATTEMPTS,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._account_id = account_id
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"api_access_token": api_token, "Content-Type": "application/json"},
        )
        self._retry_attempts = max(1, retry_attempts)
        self._retry_base_delay = retry_base_delay

    async def aclose(self) -> None:
        await self._client.aclose()

    def _conv_url(self, conversation_id: int) -> str:
        return f"{self._base}/api/v1/accounts/{self._account_id}/conversations/{conversation_id}"

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        json: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
    ) -> httpx.Response:
        """HTTP request with exponential backoff on 5xx / transport errors.

        Raises:
            httpx.HTTPStatusError — last response was 4xx or 5xx (and we
              gave up retrying). 4xx is raised on the first attempt;
              5xx is raised after `retry_attempts` exhausted attempts.
            httpx.HTTPError — transport failure persisted across retries.
        """
        last_exc: Optional[Exception] = None
        for attempt in range(1, self._retry_attempts + 1):
            try:
                resp = await self._client.request(method, url, json=json, params=params)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt >= self._retry_attempts:
                    logger.warning(
                        "chatwoot transport error — giving up",
                        extra={
                            "method": method,
                            "url": url,
                            "attempt": attempt,
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        },
                    )
                    raise
                delay = self._retry_base_delay * (2 ** (attempt - 1))
                logger.info(
                    "chatwoot transport error — retrying",
                    extra={
                        "method": method,
                        "url": url,
                        "attempt": attempt,
                        "delay_sec": delay,
                        "error_type": type(exc).__name__,
                    },
                )
                await asyncio.sleep(delay)
                continue

            if 500 <= resp.status_code < 600 and attempt < self._retry_attempts:
                delay = self._retry_base_delay * (2 ** (attempt - 1))
                logger.info(
                    "chatwoot 5xx — retrying",
                    extra={
                        "method": method,
                        "url": url,
                        "attempt": attempt,
                        "status_code": resp.status_code,
                        "delay_sec": delay,
                    },
                )
                await asyncio.sleep(delay)
                continue

            resp.raise_for_status()
            return resp

        # Only reachable if the loop exited via the transport-error branch
        # at the last attempt without raising — defensive re-raise.
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("unreachable: _request_with_retry exited without response")

    async def send_message(
        self, conversation_id: int, content: str, private: bool = False
    ) -> None:
        await self._request_with_retry(
            "POST",
            f"{self._conv_url(conversation_id)}/messages",
            json={
                "content": content,
                "message_type": "outgoing",
                "private": private,
            },
        )

    async def send_private_note(self, conversation_id: int, content: str) -> None:
        await self.send_message(conversation_id, content, private=True)

    async def toggle_status(self, conversation_id: int, status: str) -> None:
        await self._request_with_retry(
            "POST",
            f"{self._conv_url(conversation_id)}/toggle_status",
            json={"status": status},
        )

    async def add_labels(self, conversation_id: int, labels: list[str]) -> None:
        """Set labels on a conversation (replaces existing labels).

        Chatwoot's `POST /conversations/{id}/labels` REPLACES the label
        set rather than appending — that's fine for escalation because
        we set labels at most once per conversation, immediately after
        the bot flips status to `open`. Operators adding labels later
        (e.g. `kb-candidate`) won't be overwritten by the bot.

        Labels must already exist as global Labels in Chatwoot (Settings
        → Labels) for the colour/visibility to render; unknown names are
        accepted by the API but stored as plain tags with no colour.
        """
        await self._request_with_retry(
            "POST",
            f"{self._conv_url(conversation_id)}/labels",
            json={"labels": labels},
        )

    async def list_messages(self, conversation_id: int) -> list[dict]:
        """Return messages for the conversation, in Chatwoot's native order.

        The order varies by Chatwoot version (chronological vs reverse) —
        callers must sort by `created_at` themselves (see
        `main._format_history_prefix`). Used by the hybrid context loader
        to pull recent history when a conversation is reopened after the
        Dify-session retention window. Chatwoot's default page size (~20)
        is more than the `dify_history_message_count` we ever inject, so
        we don't bother paginating. Returns the raw payload list — caller
        filters by `message_type` / `private` / `content`.
        """
        resp = await self._request_with_retry(
            "GET",
            f"{self._conv_url(conversation_id)}/messages",
        )
        data = resp.json() or {}
        # Chatwoot's messages endpoint returns either `{"payload": [...]}`
        # at the top level or `{"data": {"payload": [...]}}` depending on
        # version. Handle both shapes.
        payload = data.get("payload")
        if payload is None and isinstance(data.get("data"), dict):
            payload = data["data"].get("payload")
        return payload or []

    async def list_conversations(
        self,
        *,
        status: str,
        page: int = 1,
        assignee_type: str = "me",
    ) -> dict:
        """One page of conversations filtered by status.

        Chatwoot returns 25 per page by default; the response shape is
        `{"data": {"meta": {...}, "payload": [...]}}`. Pagination is via
        the `page` query param; the caller stops when `payload` is empty
        or shorter than the page size.

        `assignee_type=me` is required by Chatwoot's API for the agent-
        bot token to see conversations (otherwise it returns []).
        """
        resp = await self._request_with_retry(
            "GET",
            f"{self._base}/api/v1/accounts/{self._account_id}/conversations",
            params={"status": status, "page": page, "assignee_type": assignee_type},
        )
        return resp.json()
