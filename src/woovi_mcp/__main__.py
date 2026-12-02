"""Entry point.

woovi-mcp                      # stdio (Claude Desktop, Claude Code, Cursor...)
woovi-mcp --http --port 8000   # Streamable HTTP at /mcp, plus /webhooks/woovi, /events, /health
"""

from __future__ import annotations

import argparse
import sys

from .config import ConfigError, load_settings
from .logging_setup import setup_logging


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="woovi-mcp", description="MCP server for the Woovi/OpenPix Pix API.")
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP (+ webhooks and SSE events)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--demo", action="store_true", help="no Woovi account: serve a seeded in-memory fake API")
    args = parser.parse_args(argv)

    if args.demo:
        from .fake import APP_ID

        settings = load_settings({"WOOVI_APP_ID": APP_ID, "WOOVI_WEBHOOK_HMAC_SECRET": "demo-secret"})
        setup_logging(settings.log_level)
        from .server import build_server

        mcp, _ = build_server(settings, transport=_demo_data().transport(), demo=True)
        print("woovi-mcp: DEMO MODE, using an in-memory fake Woovi API (no real money)", file=sys.stderr)
        _run(mcp, args)
        return

    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"woovi-mcp: configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    setup_logging(settings.log_level)

    from .server import build_server  # imported after logging is configured

    mcp, _ = build_server(settings)
    _run(mcp, args)


def _demo_data():
    """Seed the fake with today's date (Brasília, as the tools use) so "today" prompts have data."""
    from datetime import timedelta

    from .fake import seeded
    from .server import today_br

    today = today_br()
    return seeded(day=today.isoformat(), previous=(today - timedelta(days=13)).isoformat())


def _run(mcp, args: argparse.Namespace) -> None:
    if args.http:
        mcp.run("streamable-http", host=args.host, port=args.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
