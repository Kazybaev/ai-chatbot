"""Send a signed Chatwoot Agent Bot webhook to the FastAPI connector.

Usage:
    .venv\\Scripts\\python.exe scripts\\send_test_webhook.py "как восстановить логин"
    .venv\\Scripts\\python.exe scripts\\send_test_webhook.py "дайте человека"  # → user_request
    .venv\\Scripts\\python.exe scripts\\send_test_webhook.py "верните деньги, мошенники"  # → frustration

Env it reads:
    BOT_HMAC_TOKEN   — must match the connector's .env
    BOT_URL          — override target (default: http://localhost:8000/chatwoot/webhook)
    CONVERSATION_ID  — override conversation id (default: 42)
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def main() -> int:
    env = {**load_env(ROOT / ".env"), **os.environ}
    secret = env.get("BOT_HMAC_TOKEN")
    if not secret:
        print("BOT_HMAC_TOKEN is not set in .env or environment", file=sys.stderr)
        return 1
    bot_url = env.get("BOT_URL", "http://localhost:8000/chatwoot/webhook")
    conv_id = int(env.get("CONVERSATION_ID", "42"))
    text = " ".join(sys.argv[1:]) or "как восстановить логин"

    payload = {
        "event": "message_created",
        "message_type": "incoming",
        "content": text,
        "conversation": {"id": conv_id, "status": "pending"},
        "sender": {"id": 100},
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()

    print(f"→ POST {bot_url}")
    print(f"  text:  {text!r}")
    print(f"  conv:  {conv_id}")

    req = Request(
        bot_url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Chatwoot-Signature": sig,
        },
    )
    with urlopen(req, timeout=60) as resp:
        body = resp.read().decode("utf-8")
        print(f"← HTTP {resp.status}: {body}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
