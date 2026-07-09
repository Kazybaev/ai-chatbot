"""Minimal Chatwoot stub for local FastAPI smoke testing.

Listens on :3000 and prints every request it receives, so you can watch
exactly what the connector sends back to Chatwoot (outgoing message,
private note, toggle_status).

Run:  ../.venv/Scripts/python.exe scripts/dev_chatwoot_mock.py
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def _read(self) -> bytes:
        n = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(n) if n else b""

    def do_POST(self) -> None:
        body = self._read()
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = body.decode("utf-8", errors="replace")
        print(f"\n=== POST {self.path} ===", flush=True)
        print(json.dumps(data, ensure_ascii=False, indent=2), flush=True)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_args, **_kwargs) -> None:  # silence default access log
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
    print(f"Chatwoot mock listening on http://0.0.0.0:{port}", flush=True)
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
