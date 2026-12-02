"""Structured (JSON lines) logging to stderr.

stdout belongs to the MCP stdio transport, so logs must never go there. Each line is one
JSON object: {"ts", "level", "logger", "event", ...fields}. Request logs carry method, path,
status, latency and attempt, never headers or bodies.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        for key, value in (getattr(record, "fields", {}) or {}).items():
            payload.setdefault(key, value)  # fields never overwrite ts/level/logger/event
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("woovi_mcp")
    root.handlers[:] = [handler]
    root.setLevel(level)
    root.propagate = False
