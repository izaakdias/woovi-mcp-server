"""Async client for the Woovi/OpenPix REST API.

It knows nothing about MCP, so it can be reused in a worker, a CLI or a web app:

    async with WooviClient(app_id, base_url="https://api.woovi-sandbox.com") as woovi:
        charge = await woovi.create_charge(ChargeInput(value_cents=1050, comment="Pedido 42"))

Reliability rules:
- every request has a timeout (connect + read);
- 429, 5xx, timeouts and network errors are retried with exponential backoff and jitter,
  honoring `Retry-After` (capped), up to `max_retries`;
- a POST is retried only when it carries a correlationID, which Woovi uses for idempotency,
  so a retry after a lost response cannot create a second charge or refund;
- errors are raised as typed `WooviError`s with actionable messages; the AppID is never
  logged or included in an error.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from .errors import (
    WooviAuthError,
    WooviError,
    WooviNotFoundError,
    WooviRateLimitError,
    WooviUnavailableError,
    WooviValidationError,
)
from .models import ChargeInput, ChargeStatus, CustomerInput, DateRange, Page, RefundInput, new_correlation_id, safe_id

log = logging.getLogger("woovi_mcp.client")

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER_S = 30.0
USER_AGENT = "woovi-mcp-server/0.1 (+https://github.com/izaakdias/woovi-mcp-server)"


def _log_path(path: str) -> str:
    """Paths can carry a CPF/CNPJ (GET /customer/{taxID}); logs keep only the last 2 digits."""
    return re.sub(r"(?<!\d)\d{9,12}(\d{2})(?!\d)", r"***\1", path)


def _path(*parts: str) -> str:
    return "/api/v1/" + "/".join(quote(p, safe="") for p in parts)


def _woovi_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200] or response.reason_phrase
    if isinstance(body, dict):
        if isinstance(body.get("error"), str):
            return body["error"]
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            return "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors)
        if isinstance(body.get("message"), str):
            return body["message"]
    return response.reason_phrase


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class WooviClient:
    def __init__(
        self,
        app_id: str,
        base_url: str = "https://api.woovi-sandbox.com",
        *,
        timeout_s: float = 15.0,
        max_retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        account: str = "default",
    ):
        if not app_id:
            raise ValueError("app_id is required")
        self.account = account
        self._max_retries = max_retries
        self._sleep = sleep
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_s, connect=min(5.0, timeout_s)),
            headers={"Authorization": app_id, "User-Agent": USER_AGENT, "Accept": "application/json"},
            transport=transport,
        )

    async def __aenter__(self) -> WooviClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ transport

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        idempotent: bool | None = None,
    ) -> dict[str, Any]:
        if idempotent is None:
            idempotent = method in ("GET", "HEAD", "DELETE")
        params = {k: v for k, v in (params or {}).items() if v is not None}
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                response = await self._http.request(method, path, params=params, json=json)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network error"
                if idempotent and attempt < self._max_retries:
                    attempt += 1
                    await self._backoff(attempt, None, method, path, kind)
                    continue
                raise WooviUnavailableError(
                    f"Woovi API unreachable ({kind}) after {attempt + 1} attempt(s). Try again in a minute; "
                    "if it persists, check https://status.woovi.com or your network."
                ) from None

            ms = round((time.perf_counter() - started) * 1000)
            log.info(
                "woovi_request",
                extra={
                    "fields": {
                        "account": self.account,
                        "method": method,
                        "path": _log_path(path),
                        "status": response.status_code,
                        "ms": ms,
                        "attempt": attempt + 1,
                    }
                },
            )
            if response.status_code < 400:
                if not response.content:
                    return {}
                data = response.json()
                return data if isinstance(data, dict) else {"data": data}

            if response.status_code in RETRYABLE_STATUS and idempotent and attempt < self._max_retries:
                retry_after = _retry_after(response)
                if retry_after is None or retry_after <= MAX_RETRY_AFTER_S:
                    attempt += 1
                    await self._backoff(attempt, retry_after, method, path, f"HTTP {response.status_code}")
                    continue
            raise self._error(response)

    async def _backoff(self, attempt: int, retry_after: float | None, method: str, path: str, why: str) -> None:
        delay = retry_after if retry_after is not None else min(8.0, 0.5 * 2 ** (attempt - 1))
        delay += random.uniform(0, 0.25)
        log.warning(
            "woovi_retry",
            extra={
                "fields": {
                    "account": self.account,
                    "method": method,
                    "path": _log_path(path),
                    "reason": why,
                    "attempt": attempt,
                    "sleep_s": round(delay, 2),
                }
            },
        )
        await self._sleep(delay)

    def _error(self, response: httpx.Response) -> WooviError:
        status, msg = response.status_code, _woovi_message(response)
        if status in (401, 403):
            return WooviAuthError(
                f"Woovi rejected the AppID (HTTP {status}). Check WOOVI_APP_ID and that WOOVI_BASE_URL matches the "
                "environment the AppID was created in (sandbox AppIDs only work on api.woovi-sandbox.com).",
                status=status,
            )
        if status == 404:
            return WooviNotFoundError(f"Not found: {msg}. Check the id/correlationID and the account.", status=status)
        if status == 429:
            ra = _retry_after(response)
            wait = f" Retry after ~{int(ra)} s." if ra else " Wait a few seconds before retrying."
            return WooviRateLimitError("Woovi rate limit reached." + wait, retry_after_s=ra, status=status)
        if status >= 500:
            return WooviUnavailableError(f"Woovi API error (HTTP {status}): {msg}. Safe to retry later.", status=status)
        return WooviValidationError(f"Woovi rejected the request (HTTP {status}): {msg}", status=status)

    # ------------------------------------------------------------------ pagination

    async def paginate(
        self, path: str, key: str, params: dict[str, Any] | None = None, *, max_items: int = 1000, page_size: int = 100
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield every item of a list endpoint, following `pageInfo.hasNextPage`, up to `max_items`."""
        skip, seen = 0, 0
        while seen < max_items:
            data = await self.request(
                "GET", path, params={**(params or {}), "skip": skip, "limit": min(page_size, max_items - seen)}
            )
            items = data.get(key) or []
            for item in items:
                yield item
                seen += 1
                if seen >= max_items:
                    return
            info = data.get("pageInfo") or {}
            if not items or not info.get("hasNextPage"):
                return
            skip += len(items)

    # ------------------------------------------------------------------ charges

    async def create_charge(self, charge: ChargeInput) -> dict[str, Any]:
        body = charge.to_api()
        data = await self.request(
            "POST", _path("charge"), params={"return_existing": "true"}, json=body, idempotent=True
        )
        return data.get("charge") or data

    async def get_charge(self, charge_id: str) -> dict[str, Any]:
        data = await self.request("GET", _path("charge", safe_id(charge_id, "charge id")))
        return data.get("charge") or data

    async def list_charges(
        self,
        *,
        status: ChargeStatus | None = None,
        period: DateRange | None = None,
        customer: str | None = None,
        page: Page | None = None,
    ) -> dict[str, Any]:
        page = page or Page()
        params: dict[str, Any] = {"skip": page.skip, "limit": page.limit, **(period.to_query() if period else {})}
        if status:
            params["status"] = status.value
        if customer:
            params["customer"] = safe_id(customer, "customer id")
        return await self.request("GET", _path("charge"), params=params)

    # ------------------------------------------------------------------ customers

    async def create_customer(self, customer: CustomerInput) -> dict[str, Any]:
        body = customer.to_api()
        body.setdefault("correlationID", new_correlation_id("customer"))
        data = await self.request("POST", _path("customer"), json=body, idempotent=True)
        return data.get("customer") or data

    async def get_customer(self, customer_id: str) -> dict[str, Any]:
        data = await self.request("GET", _path("customer", safe_id(customer_id, "customer id")))
        return data.get("customer") or data

    async def list_customers(self, *, page: Page | None = None) -> dict[str, Any]:
        page = page or Page()
        return await self.request("GET", _path("customer"), params={"skip": page.skip, "limit": page.limit})

    # ------------------------------------------------------------------ transactions & balance

    async def list_transactions(
        self, *, period: DateRange | None = None, charge: str | None = None, page: Page | None = None
    ) -> dict[str, Any]:
        page = page or Page()
        params: dict[str, Any] = {"skip": page.skip, "limit": page.limit, **(period.to_query() if period else {})}
        if charge:
            params["charge"] = safe_id(charge, "charge id")
        return await self.request("GET", _path("transaction"), params=params)

    async def get_transaction(self, transaction_id: str) -> dict[str, Any]:
        data = await self.request("GET", _path("transaction", safe_id(transaction_id, "transaction id")))
        return data.get("transaction") or data

    async def list_accounts(self) -> list[dict[str, Any]]:
        data = await self.request("GET", _path("account"))
        return list(data.get("accounts") or [])

    async def get_balance(self, account_id: str | None = None) -> dict[str, Any]:
        """Balance of `account_id`, or of the company's default bank account."""
        if account_id:
            data = await self.request("GET", _path("account", safe_id(account_id, "account id")))
            acc = data.get("account") or data
        else:
            accounts = await self.list_accounts()
            if not accounts:
                raise WooviNotFoundError("This company has no Woovi bank account yet; create one in the dashboard.")
            acc = next((a for a in accounts if a.get("isDefault")), accounts[0])
        balance = acc.get("balance") or {}
        return {
            "accountId": acc.get("accountId"),
            "isDefault": acc.get("isDefault"),
            "total": balance.get("total"),
            "blocked": balance.get("blocked"),
            "available": balance.get("available"),
        }

    # ------------------------------------------------------------------ refunds

    async def create_refund(self, refund: RefundInput) -> dict[str, Any]:
        value = refund.value_cents
        if value is None:
            charge = await self.get_charge(refund.charge_id)
            if charge.get("status") != ChargeStatus.COMPLETED:
                raise WooviValidationError(
                    f"Charge {refund.charge_id} is {charge.get('status')}; only COMPLETED (paid) charges can be "
                    "refunded."
                )
            value = int(charge.get("value") or 0)
        body: dict[str, Any] = {"value": value, "correlationID": refund.correlation_id or new_correlation_id("refund")}
        if refund.comment:
            body["comment"] = refund.comment
        data = await self.request("POST", _path("charge", refund.charge_id, "refund"), json=body, idempotent=True)
        return data.get("refund") or data.get("pixTransactionRefund") or data

    async def get_refund(self, refund_id: str) -> dict[str, Any]:
        data = await self.request("GET", _path("refund", safe_id(refund_id, "refund id")))
        return data.get("pixTransactionRefund") or data.get("refund") or data

    async def list_charge_refunds(self, charge_id: str) -> list[dict[str, Any]]:
        data = await self.request("GET", _path("charge", safe_id(charge_id, "charge id"), "refund"))
        return list(data.get("refunds") or [])
