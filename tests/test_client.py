"""Unit tests for the reusable API client (no MCP involved)."""

from __future__ import annotations

import httpx
import pytest

from woovi_mcp.fake import APP_ID
from woovi_mcp.woovi import (
    ChargeInput,
    ChargeStatus,
    CustomerInput,
    DateRange,
    Page,
    RefundInput,
    WooviAuthError,
    WooviClient,
    WooviNotFoundError,
    WooviRateLimitError,
    WooviUnavailableError,
    WooviValidationError,
)

from .conftest import no_sleep


async def test_create_charge_sends_centavos_and_correlation_id(client, fake):
    charge = await client.create_charge(ChargeInput(value_cents=1050, comment="Pedido 42", correlation_id="order-42"))
    assert charge["value"] == 1050 and charge["status"] == "ACTIVE" and charge["brCode"]
    req = fake.requests[-1]
    assert req.method == "POST" and req.url.path == "/api/v1/charge"
    assert req.url.params["return_existing"] == "true"
    assert req.headers["authorization"] == APP_ID


async def test_create_charge_is_idempotent_by_correlation_id(client, fake):
    a = await client.create_charge(ChargeInput(value_cents=500, correlation_id="same"))
    b = await client.create_charge(ChargeInput(value_cents=500, correlation_id="same"))
    assert a["globalID"] == b["globalID"] and len(fake.charges) == 1


async def test_generated_correlation_id_when_missing(client, fake):
    await client.create_charge(ChargeInput(value_cents=100))
    assert fake.charges[0]["correlationID"].startswith("charge-")


async def test_list_charges_filters_and_paginates(client, fake):
    for i in range(5):
        fake.add_charge(f"c{i}", 100 * (i + 1), status="COMPLETED" if i % 2 == 0 else "EXPIRED")
    data = await client.list_charges(status=ChargeStatus.COMPLETED, page=Page(limit=2))
    assert [c["correlationID"] for c in data["charges"]] == ["c0", "c2"]
    assert data["pageInfo"]["hasNextPage"] is True
    req = fake.requests[-1]
    assert req.url.params["status"] == "COMPLETED" and req.url.params["limit"] == "2"


async def test_date_range_is_sent_as_utc_iso(client, fake):
    await client.list_charges(period=DateRange(start="2026-12-01", end="2026-12-01"))
    params = fake.requests[-1].url.params
    assert params["start"] == "2026-12-01T00:00:00Z"
    assert params["end"].startswith("2026-12-01T23:59:59")


async def test_paginate_follows_has_next_page(client, fake):
    for i in range(7):
        fake.add_charge(f"p{i}", 100)
    items = [c async for c in client.paginate("/api/v1/charge", "charges", page_size=3)]
    assert len(items) == 7
    capped = [c async for c in client.paginate("/api/v1/charge", "charges", max_items=4, page_size=3)]
    assert len(capped) == 4


async def test_retries_429_honoring_retry_after(fake):
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    fake.fail_next(429, retry_after="2")
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=sleep) as c:
        assert (await c.get_balance())["available"] == 150000
    assert len(waits) == 1 and 2.0 <= waits[0] <= 2.25


async def test_rate_limit_error_after_retries(fake):
    for _ in range(4):
        fake.fail_next(429, retry_after="1")
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=no_sleep, max_retries=3) as c:
        with pytest.raises(WooviRateLimitError) as err:
            await c.list_accounts()
    assert err.value.retryable and err.value.retry_after_s == 1.0


async def test_long_retry_after_is_not_waited(fake):
    fake.fail_next(429, retry_after="120")
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=no_sleep) as c:
        with pytest.raises(WooviRateLimitError) as err:
            await c.list_accounts()
    assert "120" in err.value.message


async def test_timeout_then_success(client, fake):
    fake.fail_next("timeout")
    fake.fail_next(503)
    assert (await client.list_accounts())[0]["accountId"] == "acc-1"


async def test_unavailable_after_retries(fake):
    for _ in range(4):
        fake.fail_next(503)
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=no_sleep) as c:
        with pytest.raises(WooviUnavailableError):
            await c.list_accounts()


async def test_post_without_correlation_is_not_retried(fake):
    fake.fail_next(503)
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=no_sleep) as c:
        with pytest.raises(WooviUnavailableError):
            await c.request("POST", "/api/v1/charge", json={"value": 1})
    assert len(fake.requests) == 1


async def test_auth_error_message_mentions_environment(fake):
    async with WooviClient("wrong", transport=fake.transport(), sleep=no_sleep) as c:
        with pytest.raises(WooviAuthError) as err:
            await c.list_accounts()
    assert "sandbox" in err.value.message and "wrong" not in err.value.message


async def test_not_found(client):
    with pytest.raises(WooviNotFoundError):
        await client.get_charge("missing")


async def test_balance_of_default_account(client):
    assert await client.get_balance() == {
        "accountId": "acc-1",
        "isDefault": True,
        "total": 150000,
        "blocked": 0,
        "available": 150000,
    }


async def test_full_refund_uses_charge_value(client, fake):
    fake.add_charge("paid-1", 2590)
    refund = await client.create_refund(RefundInput(charge_id="paid-1"))
    assert refund["value"] == 2590 and refund["status"] == "IN_PROCESSING"
    assert fake.requests[-1].url.path == "/api/v1/charge/paid-1/refund"


async def test_refund_of_unpaid_charge_is_refused_locally(client, fake):
    fake.add_charge("open-1", 1000, status="ACTIVE")
    with pytest.raises(WooviValidationError, match="only COMPLETED"):
        await client.create_refund(RefundInput(charge_id="open-1"))


async def test_woovi_validation_message_is_passed_through(client, fake):
    fake.add_charge("paid-2", 1000)
    with pytest.raises(WooviValidationError, match="maior que o da cobrança"):
        await client.create_refund(RefundInput(charge_id="paid-2", value_cents=5000))


async def test_get_refund_unwraps_envelope(client, fake):
    fake.add_charge("paid-3", 1000)
    await client.create_refund(RefundInput(charge_id="paid-3", correlation_id="r-3"))
    assert (await client.get_refund("r-3"))["correlationID"] == "r-3"


async def test_customer_create_and_get(client):
    created = await client.create_customer(
        CustomerInput(name="Maria Silva", tax_id="529.982.247-25", email="maria@example.com", correlation_id="cus-1")
    )
    assert created["taxID"]["taxID"] == "52998224725"
    assert (await client.get_customer("cus-1"))["name"] == "Maria Silva"


async def test_ids_are_url_encoded_and_rejected_when_unsafe(client, fake):
    with pytest.raises(ValueError):
        await client.get_charge("../account")
    with pytest.raises(ValueError):
        await client.get_charge("a b")
    with pytest.raises(WooviNotFoundError):
        await client.get_charge("abc/def==")
    assert fake.requests[-1].url.raw_path.endswith(b"/charge/abc%2Fdef%3D%3D")


async def test_network_error_is_typed(fake):
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with WooviClient(APP_ID, transport=httpx.MockTransport(boom), sleep=no_sleep) as c:
        with pytest.raises(WooviUnavailableError, match="unreachable"):
            await c.list_accounts()


async def test_request_logs_mask_tax_ids(client, fake, caplog):
    fake.customers.append({"name": "Maria", "correlationID": "c1", "taxID": {"taxID": "52998224725"}})
    with caplog.at_level("INFO", logger="woovi_mcp.client"):
        await client.get_customer("52998224725")
    logged = [r.fields["path"] for r in caplog.records if hasattr(r, "fields")]
    assert logged == ["/api/v1/customer/***25"]
    assert "52998224725" not in caplog.text
