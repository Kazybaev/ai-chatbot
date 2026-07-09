"""Inject an incoming message into a Chatwoot API inbox.

Simulates what Evolution API will do once WhatsApp is wired up. Tests the
full pipeline end-to-end: Chatwoot → AgentBot webhook → FastAPI → Dify → reply.

Usage:
    .venv\\Scripts\\python.exe scripts\\inject_chatwoot_message.py "как восстановить логин"
    .venv\\Scripts\\python.exe scripts\\inject_chatwoot_message.py "дайте человека"

Env it reads:
    CHATWOOT_API_TOKEN  — admin user access token (from .env)
    CHATWOOT_ACCOUNT_ID — usually 1 (from .env)
    INBOX_ID            — defaults to 1; override if the bot is bound to a different inbox
    CHATWOOT_HOST_URL   — defaults to http://localhost:3000 (the host-mapped Rails port)
    CONTACT_IDENTIFIER  — defaults to 'dev-test-customer'; same identifier reuses contact
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main() -> int:
    env = {**load_env(ROOT / ".env"), **os.environ}
    token = env.get("CHATWOOT_API_TOKEN")
    if not token:
        print("CHATWOOT_API_TOKEN missing in .env", file=sys.stderr)
        return 2

    host_url = env.get("CHATWOOT_HOST_URL", "http://localhost:3000").rstrip("/")
    account_id = int(env.get("CHATWOOT_ACCOUNT_ID", "1"))
    inbox_id = int(env.get("INBOX_ID", "1"))
    identifier = env.get("CONTACT_IDENTIFIER", "dev-test-customer")
    text = " ".join(sys.argv[1:]) or "как восстановить логин"

    base = f"{host_url}/api/v1/accounts/{account_id}"
    cli = httpx.Client(
        headers={"api_access_token": token, "Content-Type": "application/json"},
        timeout=30,
        follow_redirects=True,
    )

    print(f"→ chatwoot: {host_url}  account={account_id}  inbox={inbox_id}")
    print(f"  text: {text!r}")

    # 1. Find or create contact (identifier ensures reuse across runs).
    contact_id = _find_contact(cli, base, identifier)
    if contact_id is None:
        contact_id = _create_contact(cli, base, inbox_id, identifier)
    print(f"  contact id: {contact_id}")

    # 2. Find an open/pending conversation for this contact, or make a new one.
    conv_id = _find_conversation(cli, base, contact_id, inbox_id)
    if conv_id is None:
        conv_id = _create_conversation(cli, base, inbox_id, contact_id, identifier)
    print(f"  conversation id: {conv_id}")

    # 3. Post an incoming message — triggers the bot webhook.
    r = cli.post(
        f"{base}/conversations/{conv_id}/messages",
        json={"content": text, "message_type": "incoming"},
    )
    print(f"← message: HTTP {r.status_code}")
    body = _safe_json(r)
    if isinstance(body, dict):
        print(f"  message id: {body.get('id')}  status: {body.get('status')}")
    else:
        print(f"  body: {r.text[:500]}")
    if r.status_code >= 400:
        return 1
    print("\nЖди ~5-20 сек, потом смотри `docker compose logs fastapi --tail=30`.")
    return 0


def _safe_json(r: httpx.Response):
    try:
        return r.json()
    except (json.JSONDecodeError, ValueError):
        return None


def _find_contact(cli: httpx.Client, base: str, identifier: str) -> int | None:
    r = cli.get(f"{base}/contacts/search", params={"q": identifier})
    if r.status_code != 200:
        return None
    payload = (r.json() or {}).get("payload") or []
    for c in payload:
        if c.get("identifier") == identifier:
            return c["id"]
    return None


def _create_contact(cli: httpx.Client, base: str, inbox_id: int, identifier: str) -> int:
    r = cli.post(
        f"{base}/contacts",
        json={
            "inbox_id": inbox_id,
            "name": "Dev test customer",
            "identifier": identifier,
        },
    )
    if r.status_code >= 400:
        print(f"  contact create FAILED HTTP {r.status_code}: {r.text[:500]}", file=sys.stderr)
        sys.exit(1)
    data = r.json()
    return data["payload"]["contact"]["id"]


def _find_conversation(
    cli: httpx.Client, base: str, contact_id: int, inbox_id: int
) -> int | None:
    r = cli.get(f"{base}/contacts/{contact_id}/conversations")
    if r.status_code != 200:
        return None
    payload = (r.json() or {}).get("payload") or []
    for c in payload:
        if (
            c.get("inbox_id") == inbox_id
            and c.get("status") in ("pending", "open")
        ):
            return c["id"]
    return None


def _create_conversation(
    cli: httpx.Client, base: str, inbox_id: int, contact_id: int, source_id: str
) -> int:
    r = cli.post(
        f"{base}/conversations",
        json={
            "inbox_id": inbox_id,
            "contact_id": contact_id,
            "source_id": source_id,
            "status": "pending",
        },
    )
    if r.status_code >= 400:
        print(f"  conversation create FAILED HTTP {r.status_code}: {r.text[:500]}", file=sys.stderr)
        sys.exit(1)
    return r.json()["id"]


if __name__ == "__main__":
    sys.exit(main())
