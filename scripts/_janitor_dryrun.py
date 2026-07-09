"""Dry-run preview: what would the janitor resolve with a given threshold?

Usage (host venv):
    docker cp scripts/_janitor_dryrun.py supportbot-fastapi:/tmp/dryrun.py
    docker exec supportbot-fastapi python /tmp/dryrun.py --hours 1
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, "/app")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "fastapi"))

from chatwoot import ChatwootClient
from config import get_settings
from db import Store
from janitor import StaleConversationCloser, _parse_last_activity


async def main(hours: float) -> None:
    s = get_settings()
    cw = ChatwootClient(s.chatwoot_base_url, s.chatwoot_account_id, s.chatwoot_api_token)
    store = Store(s.db_path)
    j = StaleConversationCloser(chatwoot=cw, store=store, settings=s)

    threshold = datetime.now(timezone.utc) - timedelta(hours=hours)
    print(f"Pretend threshold ({hours}h ago): {threshold.isoformat()}")
    print(f"Configured janitor threshold: {s.stale_conversation_days} days")
    print("Conversations that would resolve at the pretend threshold:")
    found = 0
    for status in ("pending", "open"):
        async for conv in j._iter_conversations(status):
            la = _parse_last_activity(conv)
            if la and la < threshold:
                age_h = (datetime.now(timezone.utc) - la).total_seconds() / 3600
                print(f"  conv={conv['id']:<4} status={status:<8} last_activity={la.isoformat()} age={age_h:.1f}h")
                found += 1
    print(f"Total: {found}")
    await cw.aclose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--hours", type=float, default=1.0)
    args = p.parse_args()
    asyncio.run(main(args.hours))
