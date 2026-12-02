"""In-memory fake of the Woovi API, mounted as an httpx.MockTransport.

Used by the test suite and by `woovi-mcp --demo`, which lets anyone try the server in an MCP
client without a Woovi account.

It implements the subset this server uses, with the same paths, query params, response
envelopes and pagination (`pageInfo`). Faults can be queued to test retries:

    fake.fail_next(429, retry_after="1")   # next request gets a 429
    fake.fail_next(503)
    fake.fail_next("timeout")
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

import httpx

APP_ID = "Q2xpZW50X0lkXzEyMzQ6Q2xpZW50X1NlY3JldA=="  # fake AppID used only in tests


class FakeWoovi:
    def __init__(self) -> None:
        self.charges: list[dict[str, Any]] = []
        self.customers: list[dict[str, Any]] = []
        self.transactions: list[dict[str, Any]] = []
        self.refunds: list[dict[str, Any]] = []
        self.accounts = [
            {"accountId": "acc-1", "isDefault": True, "balance": {"total": 150000, "blocked": 0, "available": 150000}}
        ]
        self.requests: list[httpx.Request] = []
        self._faults: deque[Any] = deque()

    # -------------------------------------------------------------- helpers for tests

    def fail_next(self, status: int | str, retry_after: str | None = None) -> None:
        self._faults.append((status, retry_after))

    def add_charge(
        self,
        correlation_id: str,
        value: int,
        status: str = "COMPLETED",
        created: str = "2026-12-01T12:00:00Z",
        customer: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        charge = {
            "correlationID": correlation_id,
            "value": value,
            "status": status,
            "createdAt": created,
            "updatedAt": created,
            "globalID": f"Q2hhcmdl{len(self.charges)}",
            "brCode": "00020101021226...6304ABCD",
            "customer": customer or {},
        }
        if status == "COMPLETED":
            charge["paidAt"] = created
            self.transactions.append(
                {
                    "value": value,
                    "time": created,
                    "type": "PAYMENT",
                    "endToEndId": f"E{len(self.transactions):031d}",
                    "charge": charge,
                }
            )
        self.charges.append(charge)
        return charge

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # -------------------------------------------------------------- request handling

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != APP_ID:
            return httpx.Response(401, json={"error": "appID inválido"})
        if self._faults:
            status, retry_after = self._faults.popleft()
            if status == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            headers = {"retry-after": retry_after} if retry_after else {}
            return httpx.Response(status, json={"error": "fault injected"}, headers=headers)

        parts = [p for p in request.url.path.split("/") if p][2:]  # drop api, v1
        q = request.url.params
        body = json.loads(request.content) if request.content else {}
        method = request.method

        match parts:
            case ["charge"] if method == "POST":
                existing = self._find(self.charges, body["correlationID"])
                if existing:
                    return httpx.Response(200, json={"charge": existing})
                charge = {
                    "correlationID": body["correlationID"],
                    "value": body["value"],
                    "status": "ACTIVE",
                    "comment": body.get("comment"),
                    "customer": body.get("customer") or {},
                    "brCode": "00020101021226950014br.gov.bcb.pix...6304ABCD",
                    "paymentLinkUrl": f"https://woovi-sandbox.com/pay/{body['correlationID']}",
                    "qrCodeImage": "https://api.woovi-sandbox.com/openpix/charge/brcode/image/x.png",
                    "expiresDate": "2026-12-02T12:00:00Z",
                    "createdAt": "2026-12-01T12:00:00Z",
                    "globalID": f"Q2hhcmdl{len(self.charges)}",
                }
                self.charges.append(charge)
                return httpx.Response(200, json={"charge": charge, "brCode": charge["brCode"]})
            case ["charge"]:
                items = [c for c in self.charges if not q.get("status") or c["status"] == q["status"]]
                items = [c for c in items if self._in_range(c["createdAt"], q)]
                return self._page("charges", items, q)
            case ["charge", cid, "refund"] if method == "POST":
                charge = self._find(self.charges, cid)
                if not charge:
                    return httpx.Response(404, json={"error": "Cobrança não encontrada"})
                if body["value"] > charge["value"]:
                    return httpx.Response(400, json={"error": "Valor do reembolso maior que o da cobrança"})
                refund = {
                    "correlationID": body["correlationID"],
                    "value": body["value"],
                    "status": "IN_PROCESSING",
                    "comment": body.get("comment"),
                    "refundId": f"ref-{len(self.refunds)}",
                }
                self.refunds.append(refund)
                return httpx.Response(200, json={"refund": refund})
            case ["charge", cid]:
                charge = self._find(self.charges, cid)
                return (
                    httpx.Response(200, json={"charge": charge})
                    if charge
                    else httpx.Response(404, json={"error": "Cobrança não encontrada"})
                )
            case ["customer"] if method == "POST":
                if self._find(self.customers, body.get("correlationID", "")):
                    return httpx.Response(400, json={"error": "Cliente já existe"})
                customer = {**body, "taxID": {"taxID": body.get("taxID"), "type": "BR:CPF"}}
                self.customers.append(customer)
                return httpx.Response(200, json={"customer": customer})
            case ["customer"]:
                return self._page("customers", self.customers, q)
            case ["customer", cid]:
                customer = next(
                    (c for c in self.customers if cid in (c.get("correlationID"), (c.get("taxID") or {}).get("taxID"))),
                    None,
                )
                return (
                    httpx.Response(200, json={"customer": customer})
                    if customer
                    else httpx.Response(404, json={"error": "Cliente não encontrado"})
                )
            case ["transaction"]:
                items = [t for t in self.transactions if self._in_range(t["time"], q)]
                return self._page("transactions", items, q)
            case ["account"]:
                return httpx.Response(200, json={"accounts": self.accounts})
            case ["refund", rid]:
                refund = next((r for r in self.refunds if rid in (r["correlationID"], r["refundId"])), None)
                return (
                    httpx.Response(200, json={"pixTransactionRefund": refund})
                    if refund
                    else httpx.Response(404, json={"error": "Reembolso não encontrado"})
                )
        return httpx.Response(404, json={"error": f"route not faked: {method} {request.url.path}"})

    @staticmethod
    def _find(items: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
        return next((i for i in items if key in (i.get("correlationID"), i.get("globalID"))), None)

    @staticmethod
    def _in_range(ts: str, q: httpx.QueryParams) -> bool:
        return (not q.get("start") or ts >= q["start"][:19]) and (not q.get("end") or ts[:19] <= q["end"][:19])

    @staticmethod
    def _page(key: str, items: list[dict[str, Any]], q: httpx.QueryParams) -> httpx.Response:
        skip, limit = int(q.get("skip", 0)), int(q.get("limit", 20))
        page = items[skip : skip + limit]
        return httpx.Response(
            200,
            json={
                key: page,
                "pageInfo": {
                    "skip": skip,
                    "limit": limit,
                    "totalCount": len(items),
                    "hasPreviousPage": skip > 0,
                    "hasNextPage": skip + limit < len(items),
                },
            },
        )


DEMO_CUSTOMER = {
    "name": "Maria Silva",
    "correlationID": "cus-maria",
    "taxID": {"taxID": "52998224725", "type": "BR:CPF"},
    "email": "maria@example.com",
    "phone": "+5511912345678",
}


def seeded(day: str = "2026-12-01", previous: str = "2026-11-18") -> FakeWoovi:
    """A small, believable store: a few paid, expired and open charges on `day`, one earlier sale."""
    fake = FakeWoovi()
    fake.customers.append(DEMO_CUSTOMER)
    fake.add_charge("order-1001", 4590, customer=DEMO_CUSTOMER, created=f"{day}T10:15:00Z")
    fake.add_charge("order-1002", 1200, customer={"name": "Carlos Lima"}, created=f"{day}T11:40:00Z")
    fake.add_charge("order-1003", 8900, status="EXPIRED", customer=DEMO_CUSTOMER, created=f"{day}T09:05:00Z")
    fake.add_charge("order-1004", 3000, status="ACTIVE", created=f"{day}T13:30:00Z")
    fake.add_charge("order-0950", 2200, customer=DEMO_CUSTOMER, created=f"{previous}T16:00:00Z")
    return fake
