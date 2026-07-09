"""Create a WhatsApp instance in Evolution API and wire it to Chatwoot.

End-to-end:
  1. POSTs to /instance/create with the Chatwoot integration enabled.
     Evolution then auto-creates an API inbox in Chatwoot named
     INSTANCE_NAME and sets up its own webhook so outgoing Chatwoot
     messages go back through WhatsApp.
  2. Fetches the QR code (base64 PNG), saves it as evolution_qr.png and
     opens it in your default viewer. Scan with WhatsApp on the support
     phone (Settings → Linked devices → Link a device).
  3. Polls connection state until 'open' (= linked) or timeout.

Reads from root .env:
  CHATWOOT_API_TOKEN, CHATWOOT_ACCOUNT_ID

Reads from evolution/.env:
  AUTHENTICATION_API_KEY

CLI overrides (env or shell):
  INSTANCE_NAME       — default 'supportbot' (falls back to EVOLUTION_INSTANCE_NAME)
  EVOLUTION_BASE_URL  — default http://localhost:8080
  CHATWOOT_INTERNAL_URL — Chatwoot URL as seen from Evolution container.
                          Default http://chatwoot:3000 (same docker net).
"""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
QR_PATH = ROOT / "evolution_qr.png"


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


def open_file(path: Path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.run(["open", str(path)], check=False)
    else:
        subprocess.run(["xdg-open", str(path)], check=False)


def main() -> int:
    root_env = load_env(ROOT / ".env")
    evo_env = load_env(ROOT / "evolution" / ".env")
    env = {**root_env, **evo_env, **os.environ}

    api_key = env.get("AUTHENTICATION_API_KEY")
    if not api_key or api_key.startswith("replace"):
        print("AUTHENTICATION_API_KEY missing/placeholder in evolution/.env", file=sys.stderr)
        return 2
    cw_token = env.get("CHATWOOT_API_TOKEN")
    if not cw_token:
        print("CHATWOOT_API_TOKEN missing in .env", file=sys.stderr)
        return 2

    base = env.get("EVOLUTION_BASE_URL", "http://localhost:8080").rstrip("/")
    cw_account = int(env.get("CHATWOOT_ACCOUNT_ID", "1"))
    cw_internal_url = env.get("CHATWOOT_INTERNAL_URL", "http://chatwoot:3000")
    instance = env.get("INSTANCE_NAME") or env.get("EVOLUTION_INSTANCE_NAME") or "supportbot"

    headers = {"apikey": api_key, "Content-Type": "application/json"}
    cli = httpx.Client(timeout=30, follow_redirects=True, headers=headers)

    print(f"→ Evolution:  {base}")
    print(f"  instance:   {instance}")
    print(f"  Chatwoot:   {cw_internal_url} (account={cw_account})")

    payload = {
        "instanceName": instance,
        "qrcode": True,
        "integration": "WHATSAPP-BAILEYS",
        # Chatwoot integration block — values get persisted per-instance.
        "chatwootAccountId": str(cw_account),
        "chatwootToken": cw_token,
        "chatwootUrl": cw_internal_url,
        "chatwootSignMsg": False,
        "chatwootReopenConversation": True,
        "chatwootConversationPending": True,
        "chatwootImportContacts": False,
        "chatwootImportMessages": False,
        "chatwootNameInbox": instance,
        "chatwootMergeBrazilContacts": False,
        "chatwootDaysLimitImportMessages": 0,
        "chatwootOrganization": env.get("CHATWOOT_ORGANIZATION", "Support"),
        "chatwootLogo": "",
    }

    print("\n=== Step 1: create instance ===")
    r = cli.post(f"{base}/instance/create", json=payload)
    if r.status_code == 403 and "already in use" in r.text.lower():
        print(f"  instance '{instance}' уже существует — переиспользуем")
    elif r.status_code not in (200, 201):
        print(f"  HTTP {r.status_code}: {r.text[:800]}", file=sys.stderr)
        return 1
    else:
        print(f"  HTTP {r.status_code} OK")

    # Always-on tweaks for this instance (idempotent — /settings/set is PUT-like).
    print("\n=== Step 1b: instance settings (ignore groups) ===")
    r = cli.post(
        f"{base}/settings/set/{instance}",
        json={
            "groupsIgnore": True,
            "rejectCall": False,
            "msgCall": "",
            "alwaysOnline": False,
            "readMessages": False,
            "readStatus": False,
            "syncFullHistory": False,
        },
    )
    print(f"  HTTP {r.status_code} groupsIgnore=True")

    print("\n=== Step 2: fetch QR ===")
    qr_b64 = None
    for attempt in range(15):
        r = cli.get(f"{base}/instance/connect/{instance}")
        if r.status_code == 200:
            data = r.json()
            qr_b64 = data.get("base64") or data.get("qrcode", {}).get("base64")
            state = data.get("instance", {}).get("state") or data.get("state")
            if state == "open":
                print("  instance is already linked (state=open)")
                return 0
            if qr_b64:
                break
        time.sleep(2)
    if not qr_b64:
        print("  QR not produced — check Evolution logs", file=sys.stderr)
        return 1

    if qr_b64.startswith("data:image/"):
        qr_b64 = qr_b64.split(",", 1)[1]
    QR_PATH.write_bytes(base64.b64decode(qr_b64))
    print(f"  saved → {QR_PATH}")
    open_file(QR_PATH)
    print("  В WhatsApp на телефоне: Settings → Linked devices → Link a device → сканируй")

    print("\n=== Step 3: wait for link ===")
    for i in range(60):  # ~3 minutes
        time.sleep(3)
        r = cli.get(f"{base}/instance/connectionState/{instance}")
        if r.status_code != 200:
            continue
        state = (r.json().get("instance") or {}).get("state") or r.json().get("state")
        print(f"  [{i*3:>3}s] state={state}")
        if state == "open":
            print("\n✓ Linked! WhatsApp instance is active and tied to Chatwoot.")
            print(f"  Check Chatwoot UI — there should be a new inbox '{instance}'.")
            print(f"  Next: re-run scripts\\bootstrap_chatwoot_bot.rb so the bot")
            print(f"  picks up the new inbox.")
            return 0
        if state in ("close", "connecting"):
            continue
    print("\n  Timed out waiting for link. Open Evolution Manager UI:")
    print(f"  {base}/manager — login with AUTHENTICATION_API_KEY")
    return 1


if __name__ == "__main__":
    sys.exit(main())
