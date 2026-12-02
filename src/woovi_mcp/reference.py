"""Static reference data served as MCP resources: endpoint docs and webhook event schemas.

Kept short on purpose: a resource is read into the model's context, so each snippet says
what the endpoint does, its parameters, and which tool wraps it. Source: Woovi API docs
(developers.woovi.com/api). Webhook payloads may carry extra fields; the schemas allow them.
"""

from __future__ import annotations

ENDPOINT_DOCS: dict[str, str] = {
    "create_charge": """POST /api/v1/charge?return_existing=true  (tool: create_charge)
Creates a Pix charge. Body: value (int, centavos, required), correlationID (string, required,
idempotency key: same id returns the existing charge), comment, expiresIn (seconds),
customer {name, taxID|email|phone}, additionalInfo [{key, value}].
Returns charge with status ACTIVE, brCode (Pix copia-e-cola), paymentLinkUrl, qrCodeImage, expiresDate.""",
    "get_charge": """GET /api/v1/charge/{id}  (tool: get_charge)
id = correlationID or Woovi charge id. Status: ACTIVE (open), COMPLETED (paid), EXPIRED.""",
    "list_charges": """GET /api/v1/charge  (tool: list_charges)
Query: start, end (ISO 8601), status (ACTIVE|COMPLETED|EXPIRED), customer, skip, limit.
Response: charges[], pageInfo {skip, limit, totalCount, hasNextPage, hasPreviousPage}.""",
    "create_customer": """POST /api/v1/customer  (tool: create_customer)
Body: name (required) and at least one of taxID (CPF/CNPJ), email, phone; correlationID, address.""",
    "get_customer": """GET /api/v1/customer/{id}  (tool: get_customer)
id = correlationID or taxID.""",
    "list_customers": """GET /api/v1/customer  (tool: list_customers)
Query: skip, limit. Response: customers[], pageInfo.""",
    "get_transactions": """GET /api/v1/transaction  (tool: get_transactions)
Query: start, end, charge, pixQrCode, withdrawal, skip, limit. Each transaction has value (centavos),
time, type (e.g. PAYMENT, REFUND, WITHDRAW), endToEndId, charge.""",
    "get_balance": """GET /api/v1/account  (tool: get_balance, resource woovi://balance)
Lists the company's bank accounts; each has accountId, isDefault and balance {total, blocked, available}
in centavos. GET /api/v1/account/{accountId} returns one.""",
    "create_refund": """POST /api/v1/charge/{id}/refund  (tool: create_refund)
Refunds a paid charge. Body: value (centavos; partial refunds allowed), correlationID (idempotency
key), comment. Only COMPLETED charges can be refunded. Moves real money in production.""",
    "get_refund": """GET /api/v1/refund/{id}  (tool: get_refund)
id = refund correlationID or refund id. Status: IN_PROCESSING, CONFIRMED or REJECTED.""",
}

_CHARGE = {
    "type": "object",
    "properties": {
        "correlationID": {"type": "string"},
        "value": {"type": "integer", "description": "centavos"},
        "status": {"enum": ["ACTIVE", "COMPLETED", "EXPIRED"]},
        "brCode": {"type": "string"},
        "customer": {"type": "object"},
        "createdAt": {"type": "string", "format": "date-time"},
        "paidAt": {"type": "string", "format": "date-time"},
    },
    "additionalProperties": True,
}
_PIX = {
    "type": "object",
    "properties": {
        "value": {"type": "integer"},
        "time": {"type": "string", "format": "date-time"},
        "endToEndId": {"type": "string"},
        "transactionID": {"type": "string"},
        "payer": {"type": "object"},
    },
    "additionalProperties": True,
}


def _event(name: str, description: str, **props: object) -> dict[str, object]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": name,
        "description": description,
        "type": "object",
        "required": ["event"],
        "properties": {"event": {"const": name}, **props},
        "additionalProperties": True,
    }


WEBHOOK_SCHEMAS: dict[str, dict[str, object]] = {
    "OPENPIX:CHARGE_CREATED": _event("OPENPIX:CHARGE_CREATED", "A charge was created.", charge=_CHARGE),
    "OPENPIX:CHARGE_COMPLETED": _event("OPENPIX:CHARGE_COMPLETED", "A charge was paid.", charge=_CHARGE, pix=_PIX),
    "OPENPIX:CHARGE_EXPIRED": _event("OPENPIX:CHARGE_EXPIRED", "A charge expired unpaid.", charge=_CHARGE),
    "OPENPIX:TRANSACTION_RECEIVED": _event(
        "OPENPIX:TRANSACTION_RECEIVED",
        "A Pix arrived (charge, static QR or direct transfer).",
        pix=_PIX,
        charge=_CHARGE,
    ),
    "OPENPIX:TRANSACTION_REFUND_RECEIVED": _event(
        "OPENPIX:TRANSACTION_REFUND_RECEIVED",
        "A refund was sent back to the payer.",
        pix=_PIX,
        refund={"type": "object"},
    ),
    "OPENPIX:MOVEMENT_CONFIRMED": _event(
        "OPENPIX:MOVEMENT_CONFIRMED", "An outgoing payment was confirmed.", transaction={"type": "object"}
    ),
    "OPENPIX:MOVEMENT_FAILED": _event(
        "OPENPIX:MOVEMENT_FAILED", "An outgoing payment failed.", transaction={"type": "object"}
    ),
    "OPENPIX:MOVEMENT_REMOVED": _event(
        "OPENPIX:MOVEMENT_REMOVED", "An outgoing payment was removed.", transaction={"type": "object"}
    ),
}
