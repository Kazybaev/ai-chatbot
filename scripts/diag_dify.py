"""Probe Dify directly with the values from .env and print the raw response.

Run from project root:
    .venv\\Scripts\\python.exe scripts\\diag_dify.py
    .venv\\Scripts\\python.exe scripts\\diag_dify.py "своя реплика"
    .venv\\Scripts\\python.exe scripts\\diag_dify.py --insecure   # skip TLS verify

Uses httpx (same client as the connector), no redirect following — so we
see the real first response from Dify, not what urllib gets after a 301
silently downgrades POST → GET.
"""
from __future__ import annotations

import json
import os
import sys
import time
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


ENDPOINTS = [
    ("chatflow", "/chat-messages", lambda q: {
        "inputs": {},
        "query": q,
        "user": "diag-script",
        "response_mode": "blocking",
        "conversation_id": "",
    }),
    ("workflow", "/workflows/run", lambda q: {
        "inputs": {"query": q},
        "user": "diag-script",
        "response_mode": "blocking",
    }),
    ("completion", "/completion-messages", lambda q: {
        "inputs": {"query": q},
        "user": "diag-script",
        "response_mode": "blocking",
    }),
]


def probe(client: httpx.Client, base: str, key: str, kind: str, path: str, payload: dict) -> int:
    url = f"{base}{path}"
    print(f"\n→ POST {url}   (probing as {kind})")
    started = time.time()
    try:
        resp = client.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
        )
    except httpx.HTTPError as e:
        print(f"← {type(e).__name__}: {e}")
        return 1
    took = time.time() - started
    print(f"← HTTP {resp.status_code}   {took:.2f}s")

    # Surface redirect + method-not-allowed metadata, which is exactly what
    # masked the real problem in the previous urllib-based version.
    loc = resp.headers.get("location")
    allow = resp.headers.get("allow")
    if loc:
        print(f"  Location: {loc}   ← редирект, без follow")
    if allow:
        print(f"  Allow:    {allow}")
    server = resp.headers.get("server")
    if server:
        print(f"  Server:   {server}")

    body = resp.text
    print(f"  body: {body[:1500]}")

    if 300 <= resp.status_code < 400 and loc:
        print(f"  → Dify за прокси редиректит. Переставь DIFY_BASE_URL на {loc.rsplit('/', 1)[0]}")
        return 1
    if resp.status_code == 401:
        print("  → DIFY_API_KEY неверный или не для этого app.")
        return 1
    if resp.status_code == 404:
        print(f"  → 404 — endpoint {path} не существует в этом Dify.")
        return 1
    if resp.status_code == 405:
        print(f"  → 405 — этот app в Dify не {kind}. Пробую следующий тип…")
        return 1
    if resp.status_code == 429:
        print("  → 429 — лимит LLM. Пополни OpenAI или переключись на Ollama.")
        return 1
    if resp.status_code >= 500:
        print("  → 5xx — ошибка внутри Dify-чатфлоу (LLM ключ / неверная переменная / шаблон).")
        return 1
    if resp.status_code != 200:
        return 1

    try:
        data = resp.json()
    except ValueError:
        print("  ⚠ Ответ не JSON.")
        return 1
    ans = data.get("answer")
    if ans is None:
        ans = (data.get("data") or {}).get("outputs", {}).get("answer")
    print(f"  conversation_id: {data.get('conversation_id')}")
    print(f"  mode:            {data.get('mode')}")
    print(f"  answer (raw):    {ans[:500] if isinstance(ans, str) else ans}")
    try:
        parsed = json.loads(ans) if isinstance(ans, str) else ans
        print(f"  answer (parsed): {json.dumps(parsed, ensure_ascii=False)}")
        ok = isinstance(parsed, dict) and all(
            k in parsed for k in ("reply", "escalate", "reason", "lang")
        )
        print(f"  contract OK:     {ok}")
        print(f"  ✓ ENDPOINT TO USE: {kind} ({url})")
        if not ok:
            print("  ⚠ Финальный Answer не возвращает JSON-контракт. Проверь в Dify,")
            print("    что финальный Answer ссылается на tmpl_<domain>.output.")
    except (json.JSONDecodeError, TypeError):
        print("  ⚠ answer не парсится как JSON — Dify-чатфлоу не v3 или сломан.")
    return 0


def main() -> int:
    args = sys.argv[1:]
    insecure = "--insecure" in args
    args = [a for a in args if a != "--insecure"]
    query = " ".join(args) or "как восстановить логин"

    env = {**load_env(ROOT / ".env"), **os.environ}
    base = env.get("DIFY_BASE_URL", "").rstrip("/")
    key = env.get("DIFY_API_KEY", "")
    if not base or not key:
        print("DIFY_BASE_URL or DIFY_API_KEY missing in .env", file=sys.stderr)
        return 2

    print(f"  key:    {key[:8]}…{key[-4:]}  ({len(key)} chars)")
    print(f"  base:   {base}")
    print(f"  query:  {query!r}")
    print(f"  verify: {'OFF (--insecure)' if insecure else 'ON'}")
    print("  redirects: NOT followed (httpx default) — мы видим первый ответ Dify")

    rc = 1
    with httpx.Client(
        timeout=30,
        verify=not insecure,
        follow_redirects=False,
    ) as client:
        for kind, path, build in ENDPOINTS:
            rc = probe(client, base, key, kind, path, build(query))
            if rc == 0:
                return 0
    return rc


if __name__ == "__main__":
    sys.exit(main())
