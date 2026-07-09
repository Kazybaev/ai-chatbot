"""Bulk-create Uptime Kuma monitors and a Telegram notifier.

Idempotent: each monitor is keyed by its display name; existing ones are
left alone (we don't mutate them). The Telegram channel is similarly
keyed by name. Re-run after editing the MONITORS list to add new ones.

Reads from project-root `.env`:

    KUMA_BASE_URL=http://localhost:3001
    KUMA_USERNAME=admin
    KUMA_PASSWORD=...
    TELEGRAM_BOT_TOKEN=123456:AAH...
    TELEGRAM_CHAT_ID=12345678

Run: from project root, with the venv activated:
    .venv\\Scripts\\python.exe scripts\\setup_uptime_kuma.py

The script must run from the *host* (not inside docker) because Kuma's
admin socket is accessed via the host-published port.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from uptime_kuma_api import MonitorType, NotificationType, UptimeKumaApi
from uptime_kuma_api.exceptions import UptimeKumaException

ROOT = Path(__file__).resolve().parent.parent


def load_env() -> dict[str, str]:
    """Parse the project-root .env into a flat dict.

    We avoid python-dotenv to keep this script's dependency surface tied
    to uptime-kuma-api only.
    """
    env: dict[str, str] = {}
    env_file = ROOT / ".env"
    if not env_file.exists():
        print(f"ERROR: {env_file} not found", file=sys.stderr)
        sys.exit(1)
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        env[key] = value
    return env


# Hosts that Kuma resolves inside the docker network — Kuma itself runs
# in the stack's shared network, so all sibling containers are reachable by name.
MONITORS: list[dict] = [
    {
        "name": "FastAPI /health",
        "type": MonitorType.HTTP,
        "url": "http://fastapi:8000/health",
        "interval": 60,
        "maxretries": 2,
    },
    {
        "name": "Chatwoot UI",
        "type": MonitorType.HTTP,
        "url": "http://chatwoot:3000/",
        "interval": 60,
        "maxretries": 2,
        # Chatwoot redirects unauthenticated users to /login → 302 is OK.
        "accepted_statuscodes": ["200-299", "300-399"],
    },
    {
        "name": "Chatwoot Postgres",
        "type": MonitorType.POSTGRES,
        # uptime-kuma-api wants a libpq URI for postgres monitors.
        "databaseConnectionString": (
            "postgres://{user}:{pw}@chatwoot-postgres:5432/{db}"
        ),
        "databaseQuery": "SELECT 1",
        "interval": 60,
    },
    {
        "name": "Chatwoot Redis",
        "type": MonitorType.REDIS,
        "databaseConnectionString": "redis://:{redis_pw}@chatwoot-redis:6379",
        "interval": 60,
    },
    {
        "name": "Evolution API connection state",
        "type": MonitorType.KEYWORD,
        "url": "http://evolution-api:8080/instance/connectionState/{instance}",
        "keyword": '"state":"open"',
        "interval": 60,
        "maxretries": 2,
        "headers": '{{"apikey":"{evolution_api_key}"}}',
    },
    {
        "name": "Evolution Postgres",
        "type": MonitorType.POSTGRES,
        "databaseConnectionString": (
            "postgres://evolution:{evolution_pw}@evolution-postgres:5432/evolution"
        ),
        "databaseQuery": "SELECT 1",
        "interval": 60,
    },
    {
        "name": "Dify (external)",
        "type": MonitorType.HTTP,
        # Probe the host root, not /v1 — /v1 has no GET handler so the
        # nginx in front of Dify returns a real 404 even when the app is
        # healthy. The root returns 200 (Dify console) or 3xx (redirect
        # to login), either of which proves the host is reachable.
        "url": "{dify_host_url}",
        "interval": 120,
        "maxretries": 2,
        "accepted_statuscodes": ["200-299", "300-399"],
    },
    {
        "name": "Caddy reverse proxy",
        "type": MonitorType.PORT,
        # HTTP probe lands in Caddy's auto-https redirect and the chase
        # ends in a TLS handshake without SNI, which trips the probe.
        # A bare TCP check on :80 is enough to confirm Caddy is alive.
        "hostname": "caddy",
        "port": 80,
        "interval": 60,
        "maxretries": 2,
    },
]

NOTIFICATION_NAME = "Telegram alerts"


def ensure_notification(api: UptimeKumaApi, env: dict[str, str]) -> Optional[int]:
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        print("Telegram creds missing — skipping notification setup")
        return None

    existing = [n for n in api.get_notifications() if n.get("name") == NOTIFICATION_NAME]
    if existing:
        notif_id = existing[0]["id"]
        print(f"  notification '{NOTIFICATION_NAME}' already exists (id={notif_id})")
        return notif_id

    result = api.add_notification(
        name=NOTIFICATION_NAME,
        type=NotificationType.TELEGRAM,
        isDefault=True,  # auto-attach to monitors created via the UI later
        telegramBotToken=token,
        telegramChatID=chat_id,
    )
    notif_id = result["id"]
    print(f"  created notification '{NOTIFICATION_NAME}' (id={notif_id})")
    return notif_id


def render_template(value: str, env: dict[str, str]) -> str:
    """Substitute placeholders in monitor config with env values."""
    dify_base = env.get("DIFY_BASE_URL", "https://example.com")
    # Strip "/v1" (and any path) to get the host root, which is probeable.
    dify_host = dify_base.split("/v1", 1)[0].rstrip("/") + "/"
    return value.format(
        instance=env.get("EVOLUTION_INSTANCE_NAME", "supportbot"),
        user=env.get("CHATWOOT_POSTGRES_USER", "chatwoot"),
        pw=env.get("CHATWOOT_POSTGRES_PASSWORD", ""),
        db=env.get("CHATWOOT_POSTGRES_DB", "chatwoot"),
        redis_pw=env.get("REDIS_PASSWORD", ""),
        evolution_pw=env.get("EVOLUTION_POSTGRES_PASSWORD", ""),
        evolution_api_key=env.get("EVOLUTION_API_KEY", ""),
        dify_base_url=dify_base,
        dify_host_url=dify_host,
    )


def resolve_secrets(monitor: dict, env: dict[str, str]) -> dict:
    """Apply env substitution to string fields that look templated."""
    out = dict(monitor)
    for k, v in list(out.items()):
        if isinstance(v, str) and "{" in v and "}" in v:
            out[k] = render_template(v, env)
    return out


def ensure_monitor(
    api: UptimeKumaApi,
    monitor: dict,
    notif_id: Optional[int],
) -> None:
    name = monitor["name"]
    existing = [m for m in api.get_monitors() if m.get("name") == name]
    if existing:
        print(f"  monitor '{name}' already exists (id={existing[0]['id']})")
        return

    kwargs = dict(monitor)
    if notif_id is not None:
        kwargs["notificationIDList"] = [notif_id]
    result = api.add_monitor(**kwargs)
    print(f"  created monitor '{name}' (id={result['monitorID']})")


def main() -> int:
    env = load_env()

    # Pull Evolution apikey from evolution/.env if not in root .env.
    if not env.get("EVOLUTION_API_KEY"):
        evo_env = ROOT / "evolution" / ".env"
        if evo_env.exists():
            for line in evo_env.read_text(encoding="utf-8").splitlines():
                if line.startswith("AUTHENTICATION_API_KEY="):
                    env["EVOLUTION_API_KEY"] = line.split("=", 1)[1].strip()
                    break

    # Pull Chatwoot+Redis password from chatwoot/.env if root .env doesn't have it.
    if not env.get("REDIS_PASSWORD"):
        cw_env = ROOT / "chatwoot" / ".env"
        if cw_env.exists():
            for line in cw_env.read_text(encoding="utf-8").splitlines():
                if line.startswith("REDIS_PASSWORD="):
                    env["REDIS_PASSWORD"] = line.split("=", 1)[1].strip()
                    break

    base_url = env.get("KUMA_BASE_URL", "http://localhost:3001")
    username = env.get("KUMA_USERNAME", "admin")
    password = env.get("KUMA_PASSWORD", "")

    if not password:
        print("ERROR: KUMA_PASSWORD not set in .env", file=sys.stderr)
        return 1

    print(f"Connecting to Uptime Kuma at {base_url}...")
    api = UptimeKumaApi(base_url)
    try:
        api.login(username, password)
        print(f"  logged in as {username}")

        print("Setting up Telegram notification...")
        notif_id = ensure_notification(api, env)

        print("Setting up monitors...")
        for m in MONITORS:
            try:
                ensure_monitor(api, resolve_secrets(m, env), notif_id)
            except UptimeKumaException as exc:
                print(f"  FAILED '{m['name']}': {exc}", file=sys.stderr)

        print("\nDone. Open https://uptime.lan to see status.")
        return 0
    finally:
        api.disconnect()


if __name__ == "__main__":
    sys.exit(main())
