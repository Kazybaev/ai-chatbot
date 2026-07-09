"""One-shot probe: list conversations via Chatwoot API across assignee_types.

Run via:
    docker exec supportbot-fastapi python /tmp/_probe.py
or (host venv):
    .venv\\Scripts\\python.exe scripts\\_probe_chatwoot_assignee.py
"""
import asyncio
import sys
from pathlib import Path

# When running inside the FastAPI container, /app is on sys.path already.
# When running from the host, add fastapi/.
sys.path.insert(0, "/app")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fastapi"))

import httpx
from config import get_settings


async def probe(assignee_type: str) -> None:
    s = get_settings()
    async with httpx.AsyncClient(headers={"api_access_token": s.chatwoot_api_token}) as c:
        for status in ("pending", "open"):
            r = await c.get(
                f"{s.chatwoot_base_url}/api/v1/accounts/{s.chatwoot_account_id}/conversations",
                params={"status": status, "assignee_type": assignee_type, "page": 1},
            )
            payload = r.json().get("data", {}).get("payload", [])
            ids = [conv.get("id") for conv in payload[:8]]
            print(f"assignee={assignee_type:<11} status={status:<8} count={len(payload)} ids={ids}")


async def main():
    for kind in ("me", "assigned", "unassigned"):
        await probe(kind)


asyncio.run(main())
