"""MCP layer: tools, resources and prompts over the Woovi client.

This module only translates between MCP and `woovi_mcp.woovi.WooviClient`: it validates
arguments, picks the account, applies caching and PII masking, and turns errors into
messages the model can act on. All HTTP logic lives in the client.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Annotated, Any, ParamSpec, TypeVar
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.subscriptions import InMemorySubscriptionBus
from mcp.shared.subscriptions import ResourceUpdated
from mcp_types import ToolAnnotations
from pydantic import Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from . import analytics
from .cache import TTLCache
from .config import ConfigError, Settings
from .masking import redact
from .reference import ENDPOINT_DOCS, WEBHOOK_SCHEMAS
from .webhooks import HMAC_HEADER, MAX_BODY_BYTES, RSA_HEADER, EventHub, sse_format, verify_hmac, verify_rsa
from .woovi import (
    ChargeInput,
    ChargeStatus,
    CustomerInput,
    DateRange,
    Page,
    RefundInput,
    WooviClient,
    WooviError,
)

log = logging.getLogger("woovi_mcp.server")
P = ParamSpec("P")
R = TypeVar("R")

INSTRUCTIONS = """Woovi (OpenPix) Pix payments for a Brazilian business.
- Money is always in centavos (integers): R$ 10,50 = 1050. Responses also show formatted BRL.
- Charges are found by correlationID (your idempotency key) or Woovi id. Status: ACTIVE (open),
  COMPLETED (paid), EXPIRED.
- create_refund moves money back to the payer: confirm the charge and amount with the user first.
- List tools are paginated: pass next_skip from the previous page to continue.
- For totals and trends use summarize_sales / get_customer_charges / reconcile_payments instead of
  adding numbers yourself.
- PII (CPF/CNPJ, phone, e-mail) is masked in responses by default.
- If several accounts are configured, pass `account`; list_accounts shows them."""

BRT = ZoneInfo("America/Sao_Paulo")

DEMO_NOTE = "DEMO MODE: data comes from an in-memory fake of the Woovi API; say so when reporting results.\n"

Account = Annotated[str | None, Field(description="Configured account name; omit for the default account.")]
Limit = Annotated[int, Field(ge=1, le=100, description="Items per page (1-100).")]
Skip = Annotated[int, Field(ge=0, description="Items to skip; pass next_skip from the previous page.")]
DateArg = Annotated[str | None, Field(description="YYYY-MM-DD or ISO 8601 date-time.")]

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
MONEY_OUT = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)


def _errors_as_tool_errors(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Turn anticipated failures into ToolError so the model gets a clear, actionable message."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except WooviError as exc:
            raise ToolError(json.dumps(exc.to_dict(), ensure_ascii=False)) from None
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
            raise ToolError(f"Invalid input: {problems}") from None
        except (ConfigError, ValueError) as exc:
            raise ToolError(str(exc)) from None

    return wrapper


def _page_info(data: dict[str, Any], skip: int, count: int) -> dict[str, Any]:
    info = data.get("pageInfo") or {}
    has_next = bool(info.get("hasNextPage"))
    return {
        "skip": skip,
        "returned": count,
        "total": info.get("totalCount"),
        "has_next_page": has_next,
        "next_skip": skip + count if has_next else None,
    }


def _charge_row(c: dict[str, Any]) -> dict[str, Any]:
    customer = c.get("customer") or {}
    return {
        "correlationID": c.get("correlationID"),
        "status": c.get("status"),
        "value_cents": c.get("value"),
        "value": analytics.brl(c.get("value")),
        "customer": customer.get("name"),
        "createdAt": c.get("createdAt"),
        "paidAt": c.get("paidAt"),
    }


def _period(start: str | None, end: str | None) -> DateRange | None:
    if not start and not end:
        return None
    return DateRange.model_validate({"start": start, "end": end})


def today_br() -> date:
    """'Today' for a Brazilian business: Pix runs on Brasília time, not UTC."""
    return datetime.now(BRT).date()


def _day_range(day: str | None) -> tuple[str, str]:
    d = date.fromisoformat(day) if day else today_br()
    return d.isoformat(), d.isoformat()


class App:
    """Per-process state: one HTTP client per account, the cache, the webhook hub."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.cache = TTLCache(settings.cache_ttl_s)
        self.hub = EventHub(mask_pii=settings.mask_pii)
        self.bus = InMemorySubscriptionBus()
        self._transport = transport
        self._clients: dict[str, WooviClient] = {}

    def client(self, account: str | None) -> WooviClient:
        cfg = self.settings.account(account)
        if cfg.name not in self._clients:
            self._clients[cfg.name] = WooviClient(
                cfg.app_id,
                cfg.base_url,
                timeout_s=self.settings.timeout_s,
                max_retries=self.settings.max_retries,
                transport=self._transport,
                account=cfg.name,
            )
        return self._clients[cfg.name]

    def out(self, obj: Any) -> Any:
        return redact(obj, mask_pii=self.settings.mask_pii)

    def meta(self, account: str | None) -> dict[str, Any]:
        return self.settings.account(account).public()

    async def balance(self, account: str | None) -> dict[str, Any]:
        name = self.settings.account(account).name
        value, cache = await self.cache.get_or_load(f"{name}:balance", lambda: self.client(name).get_balance())
        return {
            **self.meta(name),
            **{k: v for k, v in value.items() if k not in ("total", "blocked", "available")},
            **{
                k: {"cents": value.get(k), "brl": analytics.brl(value.get(k))}
                for k in ("total", "blocked", "available")
            },
            "cache": cache,
        }

    async def customer(self, account: str | None, customer_id: str) -> dict[str, Any]:
        name = self.settings.account(account).name
        value, _ = await self.cache.get_or_load(
            f"{name}:customer:{customer_id}", lambda: self.client(name).get_customer(customer_id)
        )
        return value

    async def on_webhook(self, event: dict[str, Any]) -> None:
        self.cache.invalidate(f"{event['account']}:balance")
        for uri in ("woovi://events/recent", "woovi://balance", f"woovi://accounts/{event['account']}/balance"):
            await self.bus.publish(ResourceUpdated(uri=uri))


def build_server(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None, demo: bool = False
) -> tuple[MCPServer, App]:
    # httpx logs full request URLs at INFO; a customer lookup by CPF would put the CPF in the logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app = App(settings, transport)
    app.hub.on_event.append(app.on_webhook)
    mcp = MCPServer(
        "woovi",
        title="Woovi Pix",
        version="0.1.0",
        instructions=(DEMO_NOTE + INSTRUCTIONS) if demo else INSTRUCTIONS,
        subscriptions=app.bus,
    )

    # ------------------------------------------------------------------ charges

    @mcp.tool(annotations=WRITE)
    @_errors_as_tool_errors
    async def create_charge(
        value_cents: Annotated[int, Field(gt=0, description="Amount in centavos: R$ 10,50 = 1050.")],
        comment: Annotated[str | None, Field(max_length=140, description="Shown to the payer.")] = None,
        correlation_id: Annotated[
            str | None,
            Field(description="Your order id; makes the call idempotent (same id returns the existing charge)."),
        ] = None,
        expires_in_seconds: Annotated[int | None, Field(ge=60, description="Default: Woovi's (1 day).")] = None,
        customer: Annotated[CustomerInput | None, Field(description="Payer: name plus tax_id, email or phone.")] = None,
        additional_info: Annotated[dict[str, str] | None, Field(description="Up to 10 key/value pairs.")] = None,
        account: Account = None,
    ) -> dict[str, Any]:
        """Create a Pix charge and return the Pix copy-and-paste code (brCode) and payment link to send
        to the payer. Use correlation_id = your order id so retries never create a duplicate."""
        charge = ChargeInput(
            value_cents=value_cents,
            comment=comment,
            correlation_id=correlation_id,
            expires_in_seconds=expires_in_seconds,
            customer=customer,
            additional_info=additional_info,
        )
        created = await app.client(account).create_charge(charge)
        return {
            **app.meta(account),
            "charge": app.out(
                {
                    **_charge_row(created),
                    "brCode": created.get("brCode"),
                    "paymentLinkUrl": created.get("paymentLinkUrl"),
                    "qrCodeImage": created.get("qrCodeImage"),
                    "expiresDate": created.get("expiresDate"),
                    "customer": created.get("customer"),
                }
            ),
        }

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_charge(
        charge_id: Annotated[str, Field(description="correlationID or Woovi charge id.")],
        account: Account = None,
    ) -> dict[str, Any]:
        """Get one charge with its status (ACTIVE, COMPLETED = paid, EXPIRED), value, payer and Pix code."""
        charge = await app.client(account).get_charge(charge_id)
        return {**app.meta(account), "charge": app.out({**charge, "value_brl": analytics.brl(charge.get("value"))})}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def list_charges(
        status: Annotated[ChargeStatus | None, Field(description="ACTIVE, COMPLETED or EXPIRED.")] = None,
        start: DateArg = None,
        end: DateArg = None,
        limit: Limit = 20,
        skip: Skip = 0,
        account: Account = None,
    ) -> dict[str, Any]:
        """List charges, newest first, filtered by status and date range. Paginated: continue with
        skip=next_skip. For totals over a period use summarize_sales instead."""
        data = await app.client(account).list_charges(
            status=status, period=_period(start, end), page=Page(limit=limit, skip=skip)
        )
        rows = [_charge_row(c) for c in data.get("charges") or []]
        return {**app.meta(account), "charges": app.out(rows), "page": _page_info(data, skip, len(rows))}

    # ------------------------------------------------------------------ customers

    @mcp.tool(annotations=WRITE)
    @_errors_as_tool_errors
    async def create_customer(
        name: Annotated[str, Field(min_length=2, description="Full name or company name.")],
        tax_id: Annotated[str | None, Field(description="CPF or CNPJ; punctuation ignored, digits checked.")] = None,
        email: Annotated[str | None, Field(description="E-mail address.")] = None,
        phone: Annotated[str | None, Field(description="Brazilian phone with DDD, e.g. +55 11 91234-5678.")] = None,
        correlation_id: Annotated[str | None, Field(description="Your customer id; generated if omitted.")] = None,
        account: Account = None,
    ) -> dict[str, Any]:
        """Register a customer (payer). Needs a name and at least one of tax_id, email or phone."""
        customer = CustomerInput(name=name, tax_id=tax_id, email=email, phone=phone, correlation_id=correlation_id)
        created = await app.client(account).create_customer(customer)
        return {**app.meta(account), "customer": app.out(created)}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_customer(
        customer_id: Annotated[str, Field(description="Customer correlationID or CPF/CNPJ (digits).")],
        account: Account = None,
    ) -> dict[str, Any]:
        """Get one customer. Cached briefly. Next step for payment history: get_customer_charges."""
        return {**app.meta(account), "customer": app.out(await app.customer(account, customer_id))}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def list_customers(
        query: Annotated[
            str | None,
            Field(description="Optional case-insensitive filter on name or e-mail, applied to the returned page."),
        ] = None,
        limit: Limit = 20,
        skip: Skip = 0,
        account: Account = None,
    ) -> dict[str, Any]:
        """List customers, paginated. `query` narrows the current page by name/e-mail."""
        data = await app.client(account).list_customers(page=Page(limit=limit, skip=skip))
        rows = data.get("customers") or []
        if query:
            q = query.lower()
            rows = [c for c in rows if q in str(c.get("name", "")).lower() or q in str(c.get("email", "")).lower()]
        return {
            **app.meta(account),
            "customers": app.out(rows),
            "page": _page_info(data, skip, len(data.get("customers") or [])),
        }

    # ------------------------------------------------------------------ transactions & balance

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_transactions(
        start: DateArg = None,
        end: DateArg = None,
        charge_id: Annotated[str | None, Field(description="Only transactions of this charge.")] = None,
        limit: Limit = 20,
        skip: Skip = 0,
        account: Account = None,
    ) -> dict[str, Any]:
        """List Pix transactions (money in and out) with date and charge filters. Paginated."""
        data = await app.client(account).list_transactions(
            period=_period(start, end), charge=charge_id, page=Page(limit=limit, skip=skip)
        )
        rows = [{**t, "value_brl": analytics.brl(t.get("value"))} for t in data.get("transactions") or []]
        return {**app.meta(account), "transactions": app.out(rows), "page": _page_info(data, skip, len(rows))}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_balance(account: Account = None) -> dict[str, Any]:
        """Current balance (total, blocked, available) of the default Woovi bank account. Cached for a few
        seconds; if Woovi is unreachable the last known value is returned with cache.stale=true."""
        return await app.balance(account)

    # ------------------------------------------------------------------ refunds

    @mcp.tool(annotations=MONEY_OUT)
    @_errors_as_tool_errors
    async def create_refund(
        charge_id: Annotated[str, Field(description="correlationID or Woovi id of a PAID (COMPLETED) charge.")],
        value_cents: Annotated[
            int | None, Field(gt=0, description="Partial amount in centavos; omit for the full charge value.")
        ] = None,
        reason: Annotated[str | None, Field(max_length=140, description="Why; shown on the refund.")] = None,
        correlation_id: Annotated[
            str | None, Field(description="Refund idempotency key; generated if omitted.")
        ] = None,
        account: Account = None,
    ) -> dict[str, Any]:
        """Refund a paid charge back to the payer via Pix. MOVES MONEY: confirm charge and amount with the
        user before calling. Idempotent per correlation_id."""
        refund = RefundInput(
            charge_id=charge_id, value_cents=value_cents, comment=reason, correlation_id=correlation_id
        )
        created = await app.client(account).create_refund(refund)
        app.cache.invalidate(f"{app.settings.account(account).name}:balance")
        return {**app.meta(account), "refund": app.out({**created, "value_brl": analytics.brl(created.get("value"))})}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_refund(
        refund_id: Annotated[str, Field(description="Refund correlationID or id.")],
        account: Account = None,
    ) -> dict[str, Any]:
        """Check a refund's status (IN_PROCESSING, CONFIRMED or REJECTED)."""
        refund = await app.client(account).get_refund(refund_id)
        return {**app.meta(account), "refund": app.out({**refund, "value_brl": analytics.brl(refund.get("value"))})}

    # ------------------------------------------------------------------ bonus: accounts, composable & analytics

    @mcp.tool(annotations=READ)
    async def list_accounts() -> dict[str, Any]:
        """Configured Woovi accounts (names and environment, never credentials) and which is the default."""
        return {"default": settings.default_account, "accounts": [cfg.public() for cfg in settings.accounts.values()]}

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def get_customer_charges(
        customer_id: Annotated[str, Field(description="Customer correlationID or CPF/CNPJ.")],
        start: DateArg = None,
        end: DateArg = None,
        max_charges: Annotated[int, Field(ge=1, le=5000, description="How many charges to scan at most.")] = 1000,
        account: Account = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Find a customer, then all their charges in a period, with totals (paid, expired, open, average
        ticket, payment rate). Composes get_customer + list_charges, so you do not have to."""
        customer = await app.customer(account, customer_id)
        keys = {str(customer.get("correlationID") or ""), _tax_digits(customer)} - {""}
        matched, scanned = [], 0
        async for charge in app.client(account).paginate(
            "/api/v1/charge", "charges", (_period(start, end) or DateRange()).to_query(), max_items=max_charges
        ):
            scanned += 1
            c = charge.get("customer") or {}
            if keys & ({str(c.get("correlationID") or ""), _tax_digits(c)} - {""}):
                matched.append(charge)
            if ctx and scanned % 100 == 0:
                await ctx.report_progress(scanned, max_charges, f"scanned {scanned} charges")
        return {
            **app.meta(account),
            "customer": app.out(customer),
            "summary": analytics.customer_history(matched),
            "charges": app.out([_charge_row(c) for c in matched[:50]]),
            "scanned_charges": scanned,
            "truncated_list": len(matched) > 50,
        }

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def summarize_sales(
        start: DateArg = None,
        end: DateArg = None,
        max_items: Annotated[int, Field(ge=1, le=10000, description="Cap on charges/transactions read.")] = 2000,
        account: Account = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Business summary for a period (default: today, Brasília time): charges by status, revenue, conversion rate,
        average ticket, daily breakdown, transactions in/out and current balance. Numbers are computed in
        code, so use them as-is."""
        if not start and not end:
            start, end = _day_range(None)
        period = _period(start, end) or DateRange()
        client = app.client(account)
        charges = [
            c async for c in client.paginate("/api/v1/charge", "charges", period.to_query(), max_items=max_items)
        ]
        if ctx:
            await ctx.report_progress(1, 3, f"read {len(charges)} charges")
        txs = [
            t
            async for t in client.paginate(
                "/api/v1/transaction", "transactions", period.to_query(), max_items=max_items
            )
        ]
        if ctx:
            await ctx.report_progress(2, 3, f"read {len(txs)} transactions")
        try:
            balance = await app.balance(account)
        except WooviError as exc:
            balance = {"unavailable": exc.message}
        return {
            **app.meta(account),
            "period": period.to_query(),
            "charges": analytics.summarize_charges(charges),
            "transactions": analytics.summarize_transactions(txs),
            "balance": balance,
            "complete": len(charges) < max_items and len(txs) < max_items,
        }

    @mcp.tool(annotations=READ)
    @_errors_as_tool_errors
    async def reconcile_payments(
        expected: Annotated[
            list[dict[str, Any]],
            Field(description='Expected payments: [{"correlation_id": "order-1", "value_cents": 1050}, ...]'),
        ],
        start: DateArg = None,
        end: DateArg = None,
        account: Account = None,
    ) -> dict[str, Any]:
        """Compare expected payments (e.g. orders from your system) with what Woovi received, matched by
        correlationID: missing/unpaid, amount mismatches and unexpected payments."""
        for item in expected:
            if "correlation_id" not in item or "value_cents" not in item:
                raise ValueError('Each expected item needs "correlation_id" and "value_cents".')
            if int(item["value_cents"]) <= 0:
                raise ValueError("value_cents must be positive (centavos).")
        if len(expected) > 5000:
            raise ValueError("At most 5000 expected items per call; split the period.")
        period = _period(start, end) or DateRange.model_validate(
            {"start": today_br() - timedelta(days=30), "end": today_br()}
        )
        charges = [
            c
            async for c in app.client(account).paginate("/api/v1/charge", "charges", period.to_query(), max_items=10000)
        ]
        return {**app.meta(account), "period": period.to_query(), **analytics.reconcile(expected, charges)}

    @mcp.tool(annotations=READ)
    async def list_webhook_events(
        event_type: Annotated[str | None, Field(description="e.g. OPENPIX:CHARGE_COMPLETED")] = None,
        limit: Annotated[int, Field(ge=1, le=200)] = 20,
    ) -> dict[str, Any]:
        """Most recent webhook events received by this server (HTTP mode only), newest first."""
        return {"events": app.hub.recent(limit, event_type)}

    # ------------------------------------------------------------------ resources

    @mcp.resource("woovi://balance", mime_type="application/json", description="Default account balance (live).")
    async def balance_resource() -> str:
        return await _resource_json(lambda: app.balance(None))

    @mcp.resource(
        "woovi://accounts/{account}/balance",
        mime_type="application/json",
        description="Balance of a configured account (live).",
    )
    async def account_balance_resource(account: str) -> str:
        return await _resource_json(lambda: app.balance(account))

    @mcp.resource("woovi://docs", mime_type="text/markdown", description="Index of endpoint documentation.")
    def docs_index() -> str:
        lines = ["# Woovi endpoints exposed by this server", ""]
        lines += [f"- woovi://docs/{name}: {doc.splitlines()[0]}" for name, doc in ENDPOINT_DOCS.items()]
        return "\n".join(lines)

    @mcp.resource(
        "woovi://docs/{endpoint}",
        mime_type="text/markdown",
        description="Documentation snippet for one endpoint (name = tool name).",
    )
    def endpoint_doc(endpoint: str) -> str:
        if endpoint not in ENDPOINT_DOCS:
            raise ResourceError(f"No docs for '{endpoint}'. Available: {', '.join(ENDPOINT_DOCS)}.")
        return ENDPOINT_DOCS[endpoint]

    @mcp.resource(
        "woovi://webhooks/schemas", mime_type="application/json", description="Index of webhook event schemas."
    )
    def webhook_index() -> str:
        return json.dumps({e: f"woovi://webhooks/schemas/{_slug(e)}" for e in WEBHOOK_SCHEMAS}, indent=2)

    @mcp.resource(
        "woovi://webhooks/schemas/{event}",
        mime_type="application/schema+json",
        description="JSON Schema of one webhook event, e.g. charge_completed.",
    )
    def webhook_schema(event: str) -> str:
        name = "OPENPIX:" + event.upper()
        if name not in WEBHOOK_SCHEMAS:
            raise ResourceError(f"Unknown event '{event}'. Known: {', '.join(_slug(e) for e in WEBHOOK_SCHEMAS)}.")
        return json.dumps(WEBHOOK_SCHEMAS[name], indent=2)

    @mcp.resource(
        "woovi://events/recent",
        mime_type="application/json",
        description="Last webhook events received (updates are pushed to subscribers).",
    )
    def recent_events() -> str:
        return json.dumps(app.hub.recent(50), ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------ prompts

    @mcp.prompt()
    def daily_summary(day: str | None = None, account: str | None = None) -> str:
        """Summary of a day's charges, transactions and balance (default: today)."""
        d = day or today_br().isoformat()
        acc = f', account="{account}"' if account else ""
        return (
            f"Give me the daily summary for {d}.\n"
            f'1. Call summarize_sales(start="{d}", end="{d}"{acc}).\n'
            "2. Report, in this order: revenue received (paid charges), number of charges by status, "
            "conversion rate, average ticket, money in vs. out from transactions, and current available "
            "balance (mention if the balance is stale).\n"
            "3. Point out anything unusual: many EXPIRED charges, refunds, or a balance that does not "
            "match the day's movement. Use only the numbers returned by the tool; do not recompute them.\n"
            "Keep it under 12 lines, amounts in R$."
        )

    @mcp.prompt()
    def customer_report(customer_id: str, start: str | None = None, end: str | None = None) -> str:
        """Analyze a customer's payment history."""
        period = f', start="{start}", end="{end}"' if start or end else ""
        return (
            f'Analyze the payment history of customer "{customer_id}".\n'
            f'1. Call get_customer_charges(customer_id="{customer_id}"{period}).\n'
            "2. Report: total paid, number of payments, average ticket, payment rate (paid vs. expired), "
            "first and last payment, and open charges.\n"
            "3. Classify the customer (new, recurring, at risk of churn, frequent non-payer) and explain "
            "why in one sentence, citing the numbers. Do not show full CPF/CNPJ or phone."
        )

    @mcp.prompt()
    def reconciliation_check(expected_payments: str, start: str | None = None, end: str | None = None) -> str:
        """Compare expected vs received payments. expected_payments: lines 'correlation_id,value' (R$ or
        centavos), or a JSON list."""
        return (
            "Reconcile these expected payments against Woovi.\n"
            f"Expected payments as given by the user:\n{expected_payments}\n\n"
            '1. Convert them to a JSON list of {"correlation_id", "value_cents"} (R$ 10,50 = 1050; if a '
            "value has no decimal separator and looks like centavos, keep it). Ask if a line is ambiguous.\n"
            f"2. Call reconcile_payments(expected=..., start={json.dumps(start)}, end={json.dumps(end)}).\n"
            "3. Report: status, how many matched, then a table of missing/unpaid, amount mismatches and "
            "unexpected payments with what to do about each (resend charge, check order, refund...)."
        )

    # ------------------------------------------------------------------ HTTP routes (only used with --http)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok", "accounts": list(settings.accounts)})

    @mcp.custom_route("/webhooks/woovi", methods=["POST"])
    async def webhook(request: Request) -> Response:
        return await _receive_webhook(app, request)

    @mcp.custom_route("/events", methods=["GET"])
    async def events(_: Request) -> Response:
        async def gen():
            yield ": connected\n\n"
            async for event in app.hub.stream():
                yield sse_format(event)

        return StreamingResponse(
            gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    return mcp, app


async def _resource_json(load: Callable[[], Awaitable[dict[str, Any]]]) -> str:
    try:
        return json.dumps(await load(), ensure_ascii=False, indent=2)
    except (WooviError, ConfigError) as exc:
        raise ResourceError(getattr(exc, "message", str(exc))) from None


def _slug(event: str) -> str:
    return event.split(":", 1)[1].lower()


def _tax_digits(obj: dict[str, Any]) -> str:
    tax = obj.get("taxID")
    if isinstance(tax, dict):
        tax = tax.get("taxID")
    return "".join(ch for ch in str(tax or "") if ch.isdigit())


async def _receive_webhook(app: App, request: Request) -> Response:
    settings = app.settings
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    if not (settings.webhook_hmac_secret or settings.webhook_public_key):
        log.warning("webhook_rejected", extra={"fields": {"reason": "no signature verification configured"}})
        return JSONResponse({"error": "webhook verification not configured on this server"}, status_code=503)
    ok = bool(
        settings.webhook_hmac_secret
        and verify_hmac(settings.webhook_hmac_secret, body, request.headers.get(HMAC_HEADER))
    )
    ok = ok or bool(
        settings.webhook_public_key and verify_rsa(settings.webhook_public_key, body, request.headers.get(RSA_HEADER))
    )
    if not ok:
        log.warning("webhook_rejected", extra={"fields": {"reason": "bad signature"}})
        return JSONResponse({"error": "invalid signature"}, status_code=401)
    try:
        payload = json.loads(body)
        account = settings.account(request.query_params.get("account")).name
    except (ValueError, ConfigError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "expected a JSON object"}, status_code=400)
    event = await app.hub.publish(payload, account=account)
    return JSONResponse({"received": True, "id": event["id"]})
