"""Webhook intake and real-time fan-out (bonus: SSE push of payment notifications).

Flow, when the server runs over HTTP (`woovi-mcp --http`):

    Woovi --POST /webhooks/woovi--> verify signature --> EventHub
        EventHub --> GET /events          (text/event-stream, for dashboards and curl)
        EventHub --> MCP resources/updated for woovi://events/recent and woovi://balance
                     (MCP clients listening get pushed, then re-read the resource)
        EventHub --> cache invalidation   (a paid charge changes the balance)

Signatures: Woovi signs with RSA (`x-webhook-signature`, SHA-256, base64) using a public key
published in their docs, and optionally HMAC-SHA1 (`x-openpix-signature`) with a secret you
set per webhook. Configure at least one; unsigned requests are rejected.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from collections import deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .masking import redact

log = logging.getLogger("woovi_mcp.webhooks")

HMAC_HEADER = "x-openpix-signature"
RSA_HEADER = "x-webhook-signature"
MAX_BODY_BYTES = 256 * 1024


def verify_hmac(secret: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha1).digest()
    candidates = (base64.b64encode(digest).decode(), digest.hex())
    return any(hmac.compare_digest(signature.strip(), c) for c in candidates)


def _load_public_key(value: str) -> rsa.RSAPublicKey:
    text = value.strip()
    if "BEGIN" not in text:  # Woovi publishes the PEM base64-encoded once more
        text = base64.b64decode(text).decode()
    key = serialization.load_pem_public_key(text.encode())
    if not isinstance(key, rsa.RSAPublicKey):
        raise ValueError("Webhook public key must be RSA.")
    return key


def verify_rsa(public_key: str, body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    try:
        _load_public_key(public_key).verify(base64.b64decode(signature), body, padding.PKCS1v15(), hashes.SHA256())
        return True
    except (InvalidSignature, ValueError):
        return False


class EventHub:
    """Keeps the last N events and fans each new one out to every listener."""

    def __init__(self, *, keep: int = 200, mask_pii: bool = True):
        self._events: deque[dict[str, Any]] = deque(maxlen=keep)
        self._listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self._mask = mask_pii
        self._seq = 0
        self.on_event: list[Any] = []  # async callbacks(event) -> None

    def recent(self, limit: int = 20, event_type: str | None = None) -> list[dict[str, Any]]:
        items = [e for e in self._events if not event_type or e["event"] == event_type]
        return items[-limit:][::-1]

    async def publish(self, payload: dict[str, Any], *, account: str) -> dict[str, Any]:
        self._seq += 1
        event = {
            "id": self._seq,
            "received_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "account": account,
            "event": str(payload.get("event") or "UNKNOWN"),
            "data": redact(payload, mask_pii=self._mask),
        }
        self._events.append(event)
        for queue in list(self._listeners):
            if queue.full():
                queue.get_nowait()  # slow consumer: drop its oldest, never block intake
            queue.put_nowait(event)
        for callback in self.on_event:
            try:
                await callback(event)
            except Exception:  # a broken listener must not lose the webhook
                log.exception("webhook_callback_failed")
        log.info(
            "webhook_event", extra={"fields": {"event_type": event["event"], "id": event["id"], "account": account}}
        )
        return event

    async def stream(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._listeners.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._listeners.discard(queue)


def sse_format(event: dict[str, Any]) -> str:
    return f"id: {event['id']}\nevent: {event['event']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
