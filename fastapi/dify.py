import json
import logging
from typing import Optional

import httpx
from pydantic import BaseModel, Field

from config import SERVICE_NAME

logger = logging.getLogger(f"{SERVICE_NAME}.dify")


class DifyReply(BaseModel):
    reply: Optional[str] = None
    escalate: bool = False
    reason: Optional[str] = None
    lang: Optional[str] = None
    conversation_id: Optional[str] = Field(default=None)


class DifyClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 30) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        *,
        query: str,
        user: str,
        conversation_id: Optional[str] = None,
    ) -> DifyReply:
        payload = {
            "inputs": {},
            "query": query,
            "user": user,
            "response_mode": "blocking",
            "conversation_id": conversation_id or "",
        }
        resp = await self._client.post(f"{self._base}/chat-messages", json=payload)

        # Dify forgets conversations when the chatflow is republished or the
        # API key is swapped to a different app. Symptom: 404 with body
        # `{"code":"not_found","message":"Conversation Not Exists. ..."}`.
        # We can't recover the old context — just start a fresh session.
        if resp.status_code == 404 and conversation_id:
            body = resp.text
            if '"code":"not_found"' in body or "Conversation Not Exists" in body:
                logger.info(
                    "Dify lost conversation — retrying with a fresh session",
                    extra={"dify_conv_id": conversation_id},
                )
                fresh_payload = {**payload, "conversation_id": ""}
                resp = await self._client.post(f"{self._base}/chat-messages", json=fresh_payload)

        resp.raise_for_status()
        data = resp.json()

        # Dify returns the chatflow's Answer node as a JSON string inside `answer`.
        raw_answer = data.get("answer", "")
        parsed: dict = {}
        if isinstance(raw_answer, str) and raw_answer.strip():
            try:
                parsed = json.loads(raw_answer)
            except json.JSONDecodeError:
                # Chatflow emitted plain text — treat as a non-escalating reply.
                parsed = {"reply": raw_answer, "escalate": False}
        elif isinstance(raw_answer, dict):
            parsed = raw_answer

        parsed.setdefault("conversation_id", data.get("conversation_id"))
        return DifyReply.model_validate(parsed)
