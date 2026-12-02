from __future__ import annotations

import pytest
from pydantic import ValidationError

from woovi_mcp.analytics import brl, reconcile, summarize_charges
from woovi_mcp.cache import TTLCache
from woovi_mcp.config import ConfigError, load_settings
from woovi_mcp.masking import mask_email, mask_phone, mask_tax_id, redact
from woovi_mcp.woovi import ChargeInput, CustomerInput, DateRange, WooviUnavailableError


def test_customer_validation():
    c = CustomerInput(name="Ana", tax_id="529.982.247-25", phone="(11) 91234-5678")
    assert c.tax_id == "52998224725" and c.phone == "+5511912345678"
    with pytest.raises(ValidationError, match="valid CPF"):
        CustomerInput(name="Ana", tax_id="123.456.789-00")
    with pytest.raises(ValidationError, match="at least one"):
        CustomerInput(name="Ana")
    assert CustomerInput(name="Empresa", tax_id="11.222.333/0001-81").tax_id == "11222333000181"


def test_charge_validation():
    with pytest.raises(ValidationError):
        ChargeInput(value_cents=0)
    with pytest.raises(ValidationError):
        ChargeInput(value_cents=10**9)  # R$ 10 million: almost surely reais typed as centavos x100
    with pytest.raises(ValidationError):
        ChargeInput(value_cents=100, unknown="x")
    body = ChargeInput(value_cents=100, additional_info={"pedido": "42"}).to_api()
    assert body["additionalInfo"] == [{"key": "pedido", "value": "42"}]


def test_date_range_order():
    with pytest.raises(ValidationError, match="before"):
        DateRange(start="2026-12-02", end="2026-12-01")


def test_masking():
    assert mask_tax_id("52998224725") == "***.982.247-**"
    assert mask_tax_id("11222333000181") == "11.222.333/****-**"
    assert mask_phone("+5511912345678") == "+55 11 *****-5678"
    assert mask_email("maria@example.com") == "m***@example.com"
    data = {
        "customer": {
            "name": "Maria",
            "taxID": {"taxID": "52998224725", "type": "BR:CPF"},
            "email": "maria@example.com",
        },
        "Authorization": "secret",
    }
    out = redact(data)
    assert "Authorization" not in out
    assert out["customer"]["taxID"]["taxID"] == "***.982.247-**"
    assert redact(data, mask_pii=False)["customer"]["email"] == "maria@example.com"
    assert "Authorization" not in redact(data, mask_pii=False)


def test_brl():
    assert brl(1050) == "R$ 10,50"
    assert brl(123456789) == "R$ 1.234.567,89"
    assert brl(-5) == "-R$ 0,05"


def test_summarize_charges():
    charges = [
        {"status": "COMPLETED", "value": 1000, "createdAt": "2026-12-01T10:00:00Z"},
        {"status": "COMPLETED", "value": 3000, "createdAt": "2026-12-01T11:00:00Z"},
        {"status": "EXPIRED", "value": 500, "createdAt": "2026-12-01T12:00:00Z"},
        {"status": "ACTIVE", "value": 700, "createdAt": "2026-12-01T13:00:00Z"},
    ]
    s = summarize_charges(charges)
    assert s["paid"] == "R$ 40,00" and s["average_ticket"] == "R$ 20,00"
    assert s["conversion_rate"] == round(2 / 3, 4)


def test_reconcile():
    charges = [
        {"correlationID": "a", "value": 1000, "status": "COMPLETED"},
        {"correlationID": "b", "value": 900, "status": "COMPLETED"},
        {"correlationID": "c", "value": 500, "status": "ACTIVE"},
        {"correlationID": "x", "value": 100, "status": "COMPLETED"},
    ]
    r = reconcile(
        [
            {"correlation_id": "a", "value_cents": 1000},
            {"correlation_id": "b", "value_cents": 1000},
            {"correlation_id": "c", "value_cents": 500},
            {"correlation_id": "d", "value_cents": 50},
        ],
        charges,
    )
    assert r["matched"] == 1 and r["status"] == "ATTENTION"
    assert r["amount_mismatch"][0]["difference"] == "-R$ 1,00"
    assert {m["woovi_status"] for m in r["missing_or_unpaid"]} == {"ACTIVE", "NOT_FOUND"}
    assert r["unexpected_payments"] == [{"correlation_id": "x", "received": "R$ 1,00"}]


async def test_cache_ttl_and_stale_fallback():
    now = [0.0]
    cache = TTLCache(10, clock=lambda: now[0])
    calls = []

    async def load():
        calls.append(1)
        return {"v": len(calls)}

    assert (await cache.get_or_load("k", load))[0] == {"v": 1}
    assert (await cache.get_or_load("k", load))[1]["cached"] is True
    now[0] = 11

    async def down():
        raise WooviUnavailableError("down")

    value, meta = await cache.get_or_load("k", down)
    assert value == {"v": 1} and meta["stale"] is True
    cache.invalidate("k")
    with pytest.raises(WooviUnavailableError):
        await cache.get_or_load("k", down)


def test_settings_multi_account_and_errors():
    s = load_settings(
        {
            "WOOVI_ACCOUNTS": "store,events",
            "WOOVI_STORE_APP_ID": "store-secret-appid",
            "WOOVI_EVENTS_APP_ID": "b",
            "WOOVI_EVENTS_BASE_URL": "https://api.woovi.com",
            "WOOVI_DEFAULT_ACCOUNT": "events",
        }
    )
    assert s.account(None).name == "events" and not s.account(None).is_sandbox
    assert s.account("store").is_sandbox
    assert "store-secret-appid" not in repr(s.account("store")) and "store-secret-appid" not in repr(s)
    with pytest.raises(ConfigError, match="WOOVI_APP_ID"):
        load_settings({})
    with pytest.raises(ConfigError, match="WOOVI_X_APP_ID"):
        load_settings({"WOOVI_ACCOUNTS": "x"})
    with pytest.raises(ConfigError, match="https"):
        load_settings({"WOOVI_APP_ID": "a", "WOOVI_BASE_URL": "http://api.woovi.com"})
