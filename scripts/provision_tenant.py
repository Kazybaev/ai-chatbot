#!/usr/bin/env python3
"""Provision a new tenant (client) from a JSON manifest.

Scaffolds `deployments/<case>/`, generates secrets, renders the env
file(s), and prints the exact next-step commands. Safe by default: it
only writes files and prints — it does NOT touch Docker unless you pass
`--up` (and only for the `shared` / A½ topology).

Zero third-party deps (stdlib only). See:
  - docs/multi_tenant_hosting.md  — models A / A½ / B
  - docs/onboarding_checklist.md  — full intake→go-live regламент
  - deployments/example/tenant.example.json — manifest shape

Usage:
  python scripts/provision_tenant.py deployments/acme/tenant.json
  python scripts/provision_tenant.py deployments/acme/tenant.json --up
  python scripts/provision_tenant.py deployments/acme/tenant.json --force
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOYMENTS = REPO_ROOT / "deployments"
EXAMPLE = DEPLOYMENTS / "example"
ROOT_ENV_EXAMPLE = REPO_ROOT / ".env.example"
CHATWOOT_ENV_EXAMPLE = REPO_ROOT / "chatwoot" / ".env.example"
EVOLUTION_ENV_EXAMPLE = REPO_ROOT / "evolution" / ".env.example"

TBD = "TBD"
PUSH_CHANNELS = {"telegram", "instagram", "messenger", "web"}


def fail(msg: str) -> "None":
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)


def load_manifest(path: Path) -> dict:
    if not path.is_file():
        fail(f"manifest not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        fail(f"manifest is not valid JSON: {exc}")
    if not isinstance(data, dict):
        fail("manifest must be a JSON object")
    return data


def validate(m: dict) -> None:
    stack = m.get("stack_name")
    if not stack or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,30}", str(stack)):
        fail("stack_name must be lowercase [a-z0-9-], 2..31 chars")
    topo = m.get("topology")
    if topo not in ("shared", "dedicated"):
        fail("topology must be 'shared' (A½) or 'dedicated' (A)")


def patch_env(text: str, updates: dict[str, str]) -> str:
    """Set KEY=value for each key: replace an existing `KEY=...` line
    (uncommented) or append it. Values with whitespace get quoted."""
    for key, value in updates.items():
        v = str(value)
        if v and (" " in v or "\t" in v):
            v = '"' + v.replace('"', '\\"') + '"'
        pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
        replacement = f"{key}={v}"
        if pattern.search(text):
            text = pattern.sub(lambda _m: replacement, text, count=1)
        else:
            if not text.endswith("\n"):
                text += "\n"
            text += replacement + "\n"
    return text


def copy_if_absent(src: Path, dst: Path, force: bool, log: list[str]) -> None:
    if dst.exists() and not force:
        log.append(f"  keep (exists): {dst.relative_to(REPO_ROOT)}")
        return
    shutil.copyfile(src, dst)
    log.append(f"  wrote: {dst.relative_to(REPO_ROOT)}")


def gen_secret(n: int = 24) -> str:
    return secrets.token_urlsafe(n)


def render_connector_env(m: dict, bot_path: str) -> dict[str, str]:
    """Env keys the connector (config.py) cares about, from the manifest."""
    plat = m.get("platform", {}) or {}
    alerts = m.get("alerts", {}) or {}
    return {
        "STACK_NAME": m["stack_name"],
        "SERVICE_NAME": m.get("service_name") or m["stack_name"],
        "DIFY_BASE_URL": plat.get("dify_base_url", "https://dify.example.com/v1"),
        "DIFY_API_KEY": m.get("dify_api_key", TBD),
        "CHATWOOT_BASE_URL": plat.get("chatwoot_base_url", "http://chatwoot:3000"),
        "CHATWOOT_ACCOUNT_ID": str(m.get("chatwoot_account_id", TBD)),
        "CHATWOOT_API_TOKEN": m.get("chatwoot_api_token", TBD),
        "EVOLUTION_BASE_URL": plat.get("evolution_base_url", "http://evolution-api:8080"),
        "EVOLUTION_INSTANCE_NAME": m.get("evolution_instance_name", m["stack_name"]),
        "DEFAULT_LANG": m.get("default_lang", "ru"),
        "TIMEZONE": m.get("timezone", "UTC"),
        "OFF_HOURS_START": m.get("off_hours_start", "20:00"),
        "OFF_HOURS_END": m.get("off_hours_end", "09:00"),
        "BOT_WEBHOOK_PATH": bot_path,
        "TELEGRAM_BOT_TOKEN": alerts.get("telegram_bot_token", ""),
        "TELEGRAM_CHAT_ID": alerts.get("telegram_chat_id", ""),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Provision a tenant from a manifest.")
    ap.add_argument("manifest", type=Path, help="path to tenant.json")
    ap.add_argument("--up", action="store_true",
                    help="bring the connector up (shared topology only)")
    ap.add_argument("--force", action="store_true",
                    help="overwrite existing overlay files")
    args = ap.parse_args()

    # Windows consoles often default to cp1251/cp866; our paths are ASCII
    # but be robust if anything non-ASCII reaches stdout.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass

    m = load_manifest(args.manifest)
    validate(m)
    stack = m["stack_name"]
    topo = m["topology"]
    channels = [c.lower() for c in (m.get("channels") or [])]
    overlay = DEPLOYMENTS / stack
    overlay.mkdir(parents=True, exist_ok=True)

    log: list[str] = []
    bot_path = gen_secret(32)

    # --- overlay scaffolding -------------------------------------------
    copy_if_absent(EXAMPLE / "README.md", overlay / "README.md", args.force, log)
    copy_if_absent(EXAMPLE / "connector.compose.yml",
                   overlay / "connector.compose.yml", args.force, log)

    # --- connector .env (both topologies use the same connector) --------
    env_dst = overlay / ".env"
    if env_dst.exists() and not args.force:
        log.append(f"  keep (exists): {env_dst.relative_to(REPO_ROOT)}")
    else:
        base = ROOT_ENV_EXAMPLE.read_text(encoding="utf-8")
        updates = render_connector_env(m, bot_path)
        env_dst.write_text(patch_env(base, updates), encoding="utf-8")
        log.append(f"  wrote: {env_dst.relative_to(REPO_ROOT)}")

    # --- dedicated (model A): also stage chatwoot/evolution env ---------
    if topo == "dedicated":
        if CHATWOOT_ENV_EXAMPLE.is_file():
            dst = overlay / "chatwoot.env"
            if not dst.exists() or args.force:
                txt = patch_env(CHATWOOT_ENV_EXAMPLE.read_text(encoding="utf-8"),
                                {"STACK_NAME": stack})
                dst.write_text(txt, encoding="utf-8")
                log.append(f"  wrote: {dst.relative_to(REPO_ROOT)}")
        if EVOLUTION_ENV_EXAMPLE.is_file():
            dst = overlay / "evolution.env"
            if not dst.exists() or args.force:
                txt = patch_env(EVOLUTION_ENV_EXAMPLE.read_text(encoding="utf-8"),
                                {"STACK_NAME": stack})
                dst.write_text(txt, encoding="utf-8")
                log.append(f"  wrote: {dst.relative_to(REPO_ROOT)}")

    notes = build_notes(m, stack, topo, channels, bot_path)
    (overlay / "PROVISION_NOTES.md").write_text(notes, encoding="utf-8")
    log.append(f"  wrote: {(overlay / 'PROVISION_NOTES.md').relative_to(REPO_ROOT)}")

    print(f"\nProvisioned tenant '{stack}' (topology={topo}) at "
          f"{overlay.relative_to(REPO_ROOT)}\n")
    print("\n".join(log))
    print("\nNext steps -> see " f"{(overlay / 'PROVISION_NOTES.md')}\n")

    # --- optional bring-up ---------------------------------------------
    if args.up:
        if topo != "shared":
            fail("--up supports only the 'shared' topology; deploy dedicated "
                 "stacks via docs/deployment_guide.md")
        blockers = [k for k in ("chatwoot_account_id", "dify_api_key")
                    if str(m.get(k, TBD)) == TBD]
        if blockers:
            fail(f"cannot --up: {', '.join(blockers)} still TBD in manifest "
                 "(create the Account / import the chatflow first)")
        cmd = ["docker", "compose", "--env-file", str(env_dst),
               "-f", str(overlay / "connector.compose.yml"),
               "up", "-d", "--build"]
        print("Running:", " ".join(cmd), "\n")
        raise SystemExit(subprocess.call(cmd))


def build_notes(m: dict, stack: str, topo: str, channels: list[str],
                bot_path: str) -> str:
    outgoing = f"http://{stack}-fastapi:8000/chatwoot/webhook/{bot_path}"
    lines = [
        f"# Провижининг клиента `{stack}` — что дальше",
        "",
        f"Топология: **{topo}** "
        f"({'A½ — общая платформа у нас' if topo == 'shared' else 'A — выделенный стек'}).",
        "",
        "Секреты сгенерированы в `.env`. Проверьте и заполните оставшиеся `TBD`.",
        "",
        "## 1. Логический срез клиента на платформе",
        "- Chatwoot: создать **Account** клиента → вписать его id в `.env` "
        "`CHATWOOT_ACCOUNT_ID`; создать Access Token → `CHATWOOT_API_TOKEN`.",
        "- Операторов клиента добавить агентами в этот Account (роли = разделение доступа).",
        "- Dify: импортировать чатфлоу кейса (`deployments/" + stack +
        "/chatflow.yml`) как **app** → ключ в `.env` `DIFY_API_KEY`.",
    ]
    if "whatsapp" in channels:
        lines += [
            "- Evolution: создать **instance** "
            f"(`EVOLUTION_INSTANCE_NAME={m.get('evolution_instance_name', stack)}`):",
            "  `python scripts/setup_evolution_instance.py` → отсканировать QR.",
        ]
    lines += [
        "",
        "## 2. Agent Bot клиента",
        "Зарегистрировать бота в Account клиента и привязать к его инбоксам, "
        "outgoing_url:",
        f"```\n{outgoing}\n```",
        "(тот же секрет уже прописан в `.env` как `BOT_WEBHOOK_PATH`). "
        "Помощник: `scripts/bootstrap_chatwoot_bot.rb` (нацелить на Account клиента).",
        "",
        "## 3. Каналы",
    ]
    for ch in channels:
        if ch == "whatsapp":
            lines.append("- **whatsapp** — Evolution instance (см. п.1) → API-инбокс в Chatwoot.")
        elif ch == "telegram":
            lines.append("- **telegram** — нативный Telegram-инбокс (токен @BotFather). Push-канал.")
        elif ch == "email":
            lines.append("- **email** — нативный IMAP/SMTP-инбокс. Публичный вход не нужен.")
        elif ch in ("instagram", "messenger"):
            lines.append(f"- **{ch}** — Meta-приложение + FB-страница, нативный инбокс. Push-канал.")
        elif ch == "web":
            lines.append("- **web** — веб-виджет Chatwoot на сайт клиента. Push-канал.")
        else:
            lines.append(f"- **{ch}** — уточнить способ подключения.")
    if any(c in PUSH_CHANNELS for c in channels):
        lines += [
            "",
            "> Push-каналы требуют, чтобы Chatwoot был доступен извне (входящий "
            "webhook). В A½ это общий `chat.<домен>` через Cloudflare Tunnel — "
            "см. `platform_architecture.md` §15.3 и `deployments/_platform/`.",
        ]
    lines += [
        "",
        "## 4. Запуск коннектора",
    ]
    if topo == "shared":
        lines += [
            "После заполнения `CHATWOOT_ACCOUNT_ID`, `CHATWOOT_API_TOKEN`, "
            "`DIFY_API_KEY` в `.env`:",
            "```",
            f"cd deployments/{stack}",
            "docker compose --env-file .env -f connector.compose.yml up -d --build",
            "```",
            "или из корня: `python scripts/provision_tenant.py deployments/"
            f"{stack}/tenant.json --up`.",
        ]
    else:
        lines += [
            "Модель A (полный стек): скопировать `.env`→ корневой `.env`, "
            "`chatwoot.env`→`chatwoot/.env`, `evolution.env`→`evolution/.env`, "
            "проставить пароли БД/секреты и развернуть по "
            "`docs/deployment_guide.md`.",
        ]
    lines += [
        "",
        "## 5. Тест и мониторинг",
        "- Smoke: `python scripts/diag_dify.py`; прогнать сценарии "
        "`deployments/" + stack + "/escalation_matrix.md`.",
        "- Мониторинг: `python scripts/setup_uptime_kuma.py` (идемпотентен).",
        "",
        "## 6. Governance",
        f"- Хостинг: **{(m.get('governance', {}) or {}).get('hosting', 'n/a')}**. "
        "Если `our_servers` — подписать DPA до go-live "
        "(см. `docs/multi_tenant_hosting.md` §6).",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    main()
