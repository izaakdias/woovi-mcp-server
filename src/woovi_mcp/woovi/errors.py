"""Typed errors for the Woovi API client.

Each error carries a message written for whoever has to act on it (a developer or an AI
assistant): what went wrong and what to try next. None of them ever include the AppID.
"""

from __future__ import annotations


class WooviError(Exception):
    """Base class. `retryable` tells callers whether trying again later can help."""

    retryable = False

    def __init__(self, message: str, *, status: int | None = None, details: object | None = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details

    def to_dict(self) -> dict[str, object]:
        out: dict[str, object] = {"error": type(self).__name__, "message": self.message, "retryable": self.retryable}
        if self.status is not None:
            out["status"] = self.status
        return out


class WooviAuthError(WooviError):
    """401/403: the AppID is missing, wrong, or from the other environment."""


class WooviNotFoundError(WooviError):
    """404: the id or correlationID does not exist in this account."""


class WooviValidationError(WooviError):
    """400/422: Woovi rejected the payload; `message` is Woovi's own explanation."""


class WooviRateLimitError(WooviError):
    """429 after all retries."""

    retryable = True

    def __init__(self, message: str, *, retry_after_s: float | None = None, **kw):
        super().__init__(message, **kw)
        self.retry_after_s = retry_after_s

    def to_dict(self) -> dict[str, object]:
        out = super().to_dict()
        if self.retry_after_s is not None:
            out["retry_after_seconds"] = self.retry_after_s
        return out


class WooviUnavailableError(WooviError):
    """5xx, timeout or network failure after all retries."""

    retryable = True
