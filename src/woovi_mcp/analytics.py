"""Pure aggregation functions over Woovi records (no I/O, easy to test).

The model is bad at adding up 300 numbers from a JSON blob; these functions do the
arithmetic in code and give it the totals, so its summaries are exact.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any


def brl(cents: int | float | None) -> str:
    """1050 -> 'R$ 10,50' (Brazilian format)."""
    if cents is None:
        return "-"
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(round(cents))), 100)
    return f"{sign}R$ {whole:,}".replace(",", ".") + f",{frac:02d}"


def _value(item: dict[str, Any]) -> int:
    try:
        return int(item.get("value") or 0)
    except (TypeError, ValueError):
        return 0


def _day(item: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if isinstance(item.get(key), str) and len(item[key]) >= 10:
            return item[key][:10]
    return None


def summarize_charges(charges: list[dict[str, Any]]) -> dict[str, Any]:
    by_status: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "value_cents": 0})
    by_day: dict[str, dict[str, int]] = defaultdict(lambda: {"created": 0, "paid": 0, "paid_cents": 0})
    for c in charges:
        status = str(c.get("status") or "UNKNOWN")
        by_status[status]["count"] += 1
        by_status[status]["value_cents"] += _value(c)
        if day := _day(c, "createdAt"):
            by_day[day]["created"] += 1
        if status == "COMPLETED" and (day := _day(c, "paidAt", "updatedAt", "createdAt")):
            by_day[day]["paid"] += 1
            by_day[day]["paid_cents"] += _value(c)
    total = len(charges)
    paid = by_status.get("COMPLETED", {}).get("count", 0)
    closed = paid + by_status.get("EXPIRED", {}).get("count", 0)
    paid_cents = by_status.get("COMPLETED", {}).get("value_cents", 0)
    return {
        "charges": total,
        "by_status": {k: {**v, "value": brl(v["value_cents"])} for k, v in sorted(by_status.items())},
        "paid_cents": paid_cents,
        "paid": brl(paid_cents),
        "average_ticket": brl(paid_cents / paid) if paid else "-",
        "conversion_rate": round(paid / closed, 4) if closed else None,
        "conversion_note": "paid / (paid + expired); ACTIVE charges are still open and excluded",
        "by_day": {d: {**v, "paid": brl(v["paid_cents"])} for d, v in sorted(by_day.items())},
    }


def summarize_transactions(transactions: list[dict[str, Any]]) -> dict[str, Any]:
    by_type: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "value_cents": 0})
    for t in transactions:
        kind = str(t.get("type") or "UNKNOWN")
        by_type[kind]["count"] += 1
        by_type[kind]["value_cents"] += _value(t)
    incoming = sum(v["value_cents"] for k, v in by_type.items() if k in {"PAYMENT", "PIX_IN", "RECEIVED"})
    outgoing = sum(
        v["value_cents"] for k, v in by_type.items() if k in {"REFUND", "WITHDRAW", "PIX_OUT", "PAYMENT_OUT"}
    )
    return {
        "transactions": len(transactions),
        "by_type": {k: {**v, "value": brl(v["value_cents"])} for k, v in sorted(by_type.items())},
        "incoming": brl(incoming),
        "outgoing": brl(outgoing),
        "net": brl(incoming - outgoing),
    }


def customer_history(charges: list[dict[str, Any]]) -> dict[str, Any]:
    counts = Counter(str(c.get("status")) for c in charges)
    paid = [c for c in charges if c.get("status") == "COMPLETED"]
    paid_total = sum(_value(c) for c in paid)
    paid_days = sorted(d for c in paid if (d := _day(c, "paidAt", "updatedAt", "createdAt")))
    closed = counts["COMPLETED"] + counts["EXPIRED"]
    return {
        "charges": len(charges),
        "paid": counts["COMPLETED"],
        "expired": counts["EXPIRED"],
        "open": counts["ACTIVE"],
        "total_paid": brl(paid_total),
        "total_paid_cents": paid_total,
        "average_ticket": brl(paid_total / len(paid)) if paid else "-",
        "payment_rate": round(counts["COMPLETED"] / closed, 4) if closed else None,
        "first_payment": paid_days[0] if paid_days else None,
        "last_payment": paid_days[-1] if paid_days else None,
    }


def reconcile(expected: list[dict[str, Any]], charges: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare what you expected to receive with what Woovi says was paid.

    `expected` items: {"correlation_id": str, "value_cents": int}. Matching is by
    correlationID, which is how an order system and Woovi share an identifier.
    """
    by_id = {str(c.get("correlationID")): c for c in charges if c.get("correlationID")}
    matched, missing, mismatched = [], [], []
    for item in expected:
        cid, want = str(item["correlation_id"]), int(item["value_cents"])
        charge = by_id.get(cid)
        if charge is None or charge.get("status") != "COMPLETED":
            missing.append(
                {
                    "correlation_id": cid,
                    "expected": brl(want),
                    "woovi_status": charge.get("status") if charge else "NOT_FOUND",
                }
            )
        elif _value(charge) != want:
            mismatched.append(
                {
                    "correlation_id": cid,
                    "expected": brl(want),
                    "received": brl(_value(charge)),
                    "difference": brl(_value(charge) - want),
                }
            )
        else:
            matched.append(cid)
    expected_ids = {str(i["correlation_id"]) for i in expected}
    unexpected = [
        {"correlation_id": cid, "received": brl(_value(c))}
        for cid, c in by_id.items()
        if c.get("status") == "COMPLETED" and cid not in expected_ids
    ]
    exp_total = sum(int(i["value_cents"]) for i in expected)
    got_total = sum(_value(by_id[c]) for c in matched) + sum(_value(by_id[m["correlation_id"]]) for m in mismatched)
    return {
        "expected_count": len(expected),
        "matched": len(matched),
        "missing_or_unpaid": missing,
        "amount_mismatch": mismatched,
        "unexpected_payments": unexpected,
        "expected_total": brl(exp_total),
        "received_total_for_expected": brl(got_total),
        "status": "OK" if not (missing or mismatched) else "ATTENTION",
    }
