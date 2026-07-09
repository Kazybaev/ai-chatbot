"""JSON log configuration for the FastAPI connector.

All records — ours and uvicorn's — flow through a single
`pythonjsonlogger.JsonFormatter` so `docker logs supportbot-fastapi`
emits one JSON object per line. Output schema:

    {
      "timestamp": "2026-05-15T11:54:36.123+06:00",
      "level":     "INFO",
      "logger":    "supportbot.connector",
      "message":   "→ dify",
      "conv_id":   11,
      "dify_conv_id": "abc-...",
      "text":      "hello..."
    }

The first four keys are always present. Anything else comes from
`logger.info(..., extra={...})` at the call site. Dozzle/Loki can then
filter on `conv_id` or `level` directly.
"""

from __future__ import annotations

import logging

from pythonjsonlogger import jsonlogger


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        jsonlogger.JsonFormatter(
            fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
            rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )

    root = logging.getLogger()
    # Wipe any handlers attached by basicConfig / uvicorn before we owned
    # this process — otherwise the same record gets emitted twice (once
    # plain, once JSON).
    root.handlers.clear()
    root.setLevel(level.upper())
    root.addHandler(handler)

    # Uvicorn installs its own handlers on these loggers; route them
    # through our root handler instead so access logs are JSON too.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv = logging.getLogger(name)
        uv.handlers.clear()
        uv.propagate = True
