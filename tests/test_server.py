"""Integration tests: a real MCP client talks to the server in-process, the server talks to the
fake Woovi API. This checks the whole path a model would use: schemas, validation, errors,
masking, caching, resources, prompts and webhooks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx
from mcp import Client

from woovi_mcp.fake import APP_ID


def payload(result):
    assert not result.is_error, result.content[0].text
    return result.structured_content or json.loads(result.content[0].text)


async def test_create_charge_tool(server, fake):
    mcp, _ = server
    async with Client(mcp) as c:
        out = payload(
            await c.call_tool(
                "create_charge",
                {
                    "value_cents": 2590,
                    "comment": "Pedido 7",
                    "correlation_id": "order-7",
                    "customer": {"name": "Maria Silva", "tax_id": "529.982.247-25", "email": "maria@example.com"},
                },
            )
        )
    charge = out["charge"]
    assert charge["value"] == "R$ 25,90" and charge["brCode"] and charge["status"] == "ACTIVE"
    assert charge["customer"]["taxID"] == "***.982.247-**"  # masked in the response
    assert fake.charges[0]["customer"]["taxID"] == "52998224725"  # but sent in full to Woovi
    assert out["environment"] == "sandbox"


async def test_invalid_input_returns_actionable_error(server):
    mcp, _ = server
    async with Client(mcp) as c:
        bad_cpf = await c.call_tool("create_customer", {"name": "Ana", "tax_id": "111.111.111-11"})
        zero = await c.call_tool("create_charge", {"value_cents": 0})
    assert bad_cpf.is_error and "valid CPF" in bad_cpf.content[0].text
    assert zero.is_error


async def test_woovi_error_is_structured_and_has_no_secret(server):
    mcp, _ = server
    async with Client(mcp) as c:
        res = await c.call_tool("get_charge", {"charge_id": "nope"})
    assert res.is_error
    err = json.loads(res.content[0].text.split(": ", 1)[1])  # SDK prefixes "Error executing tool ..."
    assert err["error"] == "WooviNotFoundError" and err["retryable"] is False
    assert APP_ID not in res.content[0].text


async def test_list_charges_pagination(server, fake):
    for i in range(25):
        fake.add_charge(f"c{i:02d}", 100)
    mcp, _ = server
    async with Client(mcp) as c:
        first = payload(await c.call_tool("list_charges", {"limit": 10}))
        second = payload(await c.call_tool("list_charges", {"limit": 10, "skip": first["page"]["next_skip"]}))
    assert first["page"] == {"skip": 0, "returned": 10, "total": 25, "has_next_page": True, "next_skip": 10}
    assert second["charges"][0]["correlationID"] == "c10"


async def test_balance_is_cached(server, fake):
    mcp, _ = server
    async with Client(mcp) as c:
        a = payload(await c.call_tool("get_balance", {}))
        b = payload(await c.call_tool("get_balance", {}))
    assert a["available"] == {"cents": 150000, "brl": "R$ 1.500,00"}
    assert b["cache"]["cached"] is True
    assert sum(r.url.path == "/api/v1/account" for r in fake.requests) == 1


async def test_refund_flow_invalidates_balance(server, fake):
    fake.add_charge("paid-9", 4000)
    mcp, app = server
    async with Client(mcp) as c:
        await c.call_tool("get_balance", {})
        refund = payload(
            await c.call_tool("create_refund", {"charge_id": "paid-9", "value_cents": 1000, "reason": "item faltando"})
        )
        status = payload(await c.call_tool("get_refund", {"refund_id": refund["refund"]["correlationID"]}))
        await c.call_tool("get_balance", {})
    assert refund["refund"]["value_brl"] == "R$ 10,00" and status["refund"]["status"] == "IN_PROCESSING"
    assert sum(r.url.path == "/api/v1/account" for r in fake.requests) == 2


async def test_refund_tool_is_marked_destructive(server):
    mcp, _ = server
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert tools["create_refund"].annotations.destructive_hint is True
    assert tools["get_balance"].annotations.read_only_hint is True


async def test_customer_charges_composes(server, fake):
    maria = {"name": "Maria", "correlationID": "cus-1", "taxID": {"taxID": "52998224725"}}
    fake.customers.append(
        {"name": "Maria", "correlationID": "cus-1", "taxID": {"taxID": "52998224725"}, "email": "maria@example.com"}
    )
    fake.add_charge("m1", 1000, customer=maria, created="2026-11-01T10:00:00Z")
    fake.add_charge("m2", 3000, customer=maria, created="2026-11-20T10:00:00Z")
    fake.add_charge("m3", 500, status="EXPIRED", customer=maria)
    fake.add_charge("other", 9999, customer={"name": "João", "correlationID": "cus-2"})
    mcp, _ = server
    async with Client(mcp) as c:
        out = payload(await c.call_tool("get_customer_charges", {"customer_id": "cus-1"}))
    s = out["summary"]
    assert s["paid"] == 2 and s["expired"] == 1 and s["total_paid"] == "R$ 40,00"
    assert s["first_payment"] == "2026-11-01" and out["customer"]["email"] == "m***@example.com"


async def test_summarize_sales_and_reconcile(server, fake):
    fake.add_charge("o1", 1000)
    fake.add_charge("o2", 2000)
    fake.add_charge("o3", 700, status="EXPIRED")
    mcp, _ = server
    async with Client(mcp) as c:
        summary = payload(await c.call_tool("summarize_sales", {"start": "2026-12-01", "end": "2026-12-01"}))
        rec = payload(
            await c.call_tool(
                "reconcile_payments",
                {
                    "expected": [
                        {"correlation_id": "o1", "value_cents": 1000},
                        {"correlation_id": "o3", "value_cents": 700},
                    ],
                    "start": "2026-12-01",
                    "end": "2026-12-01",
                },
            )
        )
    assert summary["charges"]["paid"] == "R$ 30,00" and summary["transactions"]["incoming"] == "R$ 30,00"
    assert rec["matched"] == 1 and rec["missing_or_unpaid"][0]["woovi_status"] == "EXPIRED"
    assert rec["unexpected_payments"][0]["correlation_id"] == "o2"


async def test_resources_and_prompts(server):
    mcp, _ = server
    async with Client(mcp) as c:
        balance = json.loads((await c.read_resource("woovi://balance")).contents[0].text)
        doc = (await c.read_resource("woovi://docs/create_refund")).contents[0].text
        schema = json.loads((await c.read_resource("woovi://webhooks/schemas/charge_completed")).contents[0].text)
        prompt = await c.get_prompt("daily_summary", {"day": "2026-12-01"})
    assert balance["available"]["cents"] == 150000
    assert "POST /api/v1/charge/{id}/refund" in doc
    assert schema["properties"]["event"]["const"] == "OPENPIX:CHARGE_COMPLETED"
    assert "summarize_sales" in prompt.messages[0].content.text


async def test_multi_account(fake, monkeypatch):
    from woovi_mcp.config import load_settings
    from woovi_mcp.server import build_server

    settings = load_settings(
        {"WOOVI_ACCOUNTS": "loja,eventos", "WOOVI_LOJA_APP_ID": APP_ID, "WOOVI_EVENTOS_APP_ID": "other-app-id"}
    )
    mcp, _ = build_server(settings, transport=fake.transport())
    async with Client(mcp) as c:
        accounts = payload(await c.call_tool("list_accounts", {}))
        ok = await c.call_tool("get_balance", {"account": "loja"})
        wrong_key = await c.call_tool("get_balance", {"account": "eventos"})
        unknown = await c.call_tool("get_balance", {"account": "nope"})
    assert accounts["default"] == "loja" and "other-app-id" not in json.dumps(accounts)
    assert not ok.is_error and wrong_key.is_error and "AppID" in wrong_key.content[0].text
    assert unknown.is_error and "Configured accounts" in unknown.content[0].text


def _sign(body: bytes) -> str:
    return base64.b64encode(hmac.new(b"whsec-test", body, hashlib.sha1).digest()).decode()


async def test_webhook_signature_and_fanout(server):
    mcp, app = server
    http = mcp.streamable_http_app()
    body = json.dumps(
        {
            "event": "OPENPIX:CHARGE_COMPLETED",
            "charge": {
                "correlationID": "o1",
                "value": 1000,
                "status": "COMPLETED",
                "customer": {"taxID": {"taxID": "52998224725"}},
            },
        }
    ).encode()
    transport = httpx.ASGITransport(app=http)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as h:
        bad = await h.post("/webhooks/woovi", content=body, headers={"x-openpix-signature": "nope"})
        good = await h.post("/webhooks/woovi", content=body, headers={"x-openpix-signature": _sign(body)})
        health = await h.get("/health")
    assert bad.status_code == 401 and good.status_code == 200 and health.json()["status"] == "ok"
    events = app.hub.recent()
    assert events[0]["event"] == "OPENPIX:CHARGE_COMPLETED"
    assert events[0]["data"]["charge"]["customer"]["taxID"]["taxID"] == "***.982.247-**"
    async with Client(mcp) as c:
        listed = payload(await c.call_tool("list_webhook_events", {}))
    assert listed["events"][0]["id"] == 1


async def test_webhook_rejected_when_verification_not_configured(fake):
    from woovi_mcp.config import load_settings
    from woovi_mcp.server import build_server

    mcp, _ = build_server(load_settings({"WOOVI_APP_ID": APP_ID}), transport=fake.transport())
    transport = httpx.ASGITransport(app=mcp.streamable_http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as h:
        r = await h.post("/webhooks/woovi", content=b"{}")
    assert r.status_code == 503
