"""Small async TTL cache with stale fallback.

Used for data that is read often and changes slowly from the model's point of view
(balance, customer records). Two properties matter for an MCP server:

- concurrent misses for the same key share one upstream call (no thundering herd when a
  model fires several tool calls at once);
- when Woovi is down or rate-limiting, the last good value is served marked `stale`,
  so the assistant can still answer ("balance as of 40 s ago") instead of failing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .woovi.errors import WooviError


@dataclass
class _Entry:
    value: Any
    stored_at: float


class TTLCache:
    def __init__(self, ttl_s: float, *, clock: Callable[[], float] = time.monotonic, max_entries: int = 1000):
        self.ttl_s = ttl_s
        self._clock = clock
        self._max = max_entries
        self._data: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def invalidate(self, prefix: str = "") -> None:
        for key in [k for k in self._data if k.startswith(prefix)]:
            del self._data[key]

    async def get_or_load(self, key: str, loader: Callable[[], Awaitable[Any]]) -> tuple[Any, dict[str, Any]]:
        """Returns (value, meta) where meta = {cached, stale, age_seconds}."""
        entry = self._data.get(key)
        if entry and self._fresh(entry):
            return entry.value, self._meta(entry, cached=True)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._data.get(key)
            if entry and self._fresh(entry):
                return entry.value, self._meta(entry, cached=True)
            try:
                value = await loader()
            except WooviError as exc:
                if entry is not None and exc.retryable:
                    return entry.value, {**self._meta(entry, cached=True), "stale": True, "stale_reason": exc.message}
                raise
            if len(self._data) >= self._max:
                self._data.pop(next(iter(self._data)))
            self._data[key] = _Entry(value, self._clock())
            return value, {"cached": False, "stale": False, "age_seconds": 0}

    def _fresh(self, entry: _Entry) -> bool:
        return self.ttl_s > 0 and self._clock() - entry.stored_at < self.ttl_s

    def _meta(self, entry: _Entry, *, cached: bool) -> dict[str, Any]:
        return {"cached": cached, "stale": False, "age_seconds": round(self._clock() - entry.stored_at, 1)}
