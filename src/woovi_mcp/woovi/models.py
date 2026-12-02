"""Pydantic models that validate every input before it reaches the Woovi API.

Money is always an integer number of centavos, as in the Woovi API (R$ 10,50 -> 1050).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, time
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

# Pix charges above this would almost always be a unit mistake (reais typed as centavos x100).
MAX_VALUE_CENTS = 100_000_000  # R$ 1.000.000,00
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:\-=+/]{1,200}$")

Cents = Annotated[int, Field(gt=0, le=MAX_VALUE_CENTS, description="Amount in centavos (R$ 10,50 = 1050).")]


def new_correlation_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:20]}"


def safe_id(value: str, what: str = "id") -> str:
    """IDs go into URL paths, so only a conservative alphabet is allowed (no '/', '?', '#', spaces)."""
    value = value.strip()
    if not _SAFE_ID.match(value) or ".." in value:
        raise ValueError(f"Invalid {what}: use the exact value returned by Woovi (letters, digits, - _ . : = +).")
    return value


def only_digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def valid_cpf(digits: str) -> bool:
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    for n in (9, 10):
        total = sum(int(digits[i]) * (n + 1 - i) for i in range(n))
        if (total * 10 % 11) % 10 != int(digits[n]):
            return False
    return True


def valid_cnpj(digits: str) -> bool:
    if len(digits) != 14 or digits == digits[0] * 14:
        return False
    weights = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    for n in (12, 13):
        w = weights if n == 12 else [6, *weights]
        total = sum(int(digits[i]) * w[i] for i in range(n))
        check = 0 if total % 11 < 2 else 11 - total % 11
        if check != int(digits[n]):
            return False
    return True


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChargeStatus(StrEnum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    EXPIRED = "EXPIRED"


class CustomerInput(_Base):
    name: str = Field(min_length=2, max_length=120)
    tax_id: str | None = Field(None, description="CPF (11 digits) or CNPJ (14 digits); punctuation is ignored.")
    email: EmailStr | None = None
    phone: str | None = Field(None, description="Brazilian phone with DDD, e.g. +55 11 91234-5678.")
    correlation_id: str | None = Field(None, max_length=100)

    @field_validator("tax_id")
    @classmethod
    def _tax_id(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        digits = only_digits(v)
        if not (valid_cpf(digits) or valid_cnpj(digits)):
            raise ValueError("tax_id is not a valid CPF (11 digits) or CNPJ (14 digits); check the digits.")
        return digits

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        digits = only_digits(v)
        if len(digits) in (10, 11):
            digits = "55" + digits
        if not (digits.startswith("55") and len(digits) in (12, 13)):
            raise ValueError("phone must be a Brazilian number with DDD, e.g. +55 11 91234-5678.")
        return "+" + digits

    @model_validator(mode="after")
    def _one_contact(self) -> CustomerInput:
        if not (self.tax_id or self.email or self.phone):
            raise ValueError("Give at least one of tax_id, email or phone; Woovi requires it.")
        return self

    def to_api(self) -> dict[str, object]:
        body: dict[str, object] = {"name": self.name}
        for key, api_key in (
            ("tax_id", "taxID"),
            ("email", "email"),
            ("phone", "phone"),
            ("correlation_id", "correlationID"),
        ):
            value = getattr(self, key)
            if value:
                body[api_key] = str(value)
        return body


class ChargeInput(_Base):
    value_cents: Cents
    correlation_id: str | None = Field(None, max_length=100, description="Idempotency key; generated if omitted.")
    comment: str | None = Field(None, max_length=140)
    expires_in_seconds: int | None = Field(None, ge=60, le=60 * 60 * 24 * 30)
    customer: CustomerInput | None = None
    additional_info: dict[str, str] | None = Field(None, description="Up to 10 key/value pairs shown on the charge.")

    @field_validator("additional_info")
    @classmethod
    def _info(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v and len(v) > 10:
            raise ValueError("additional_info accepts at most 10 entries.")
        return v

    def to_api(self) -> dict[str, object]:
        body: dict[str, object] = {
            "value": self.value_cents,
            "correlationID": self.correlation_id or new_correlation_id("charge"),
        }
        if self.comment:
            body["comment"] = self.comment
        if self.expires_in_seconds:
            body["expiresIn"] = self.expires_in_seconds
        if self.customer:
            body["customer"] = self.customer.to_api()
        if self.additional_info:
            body["additionalInfo"] = [{"key": k, "value": v} for k, v in self.additional_info.items()]
        return body


class RefundInput(_Base):
    charge_id: str = Field(description="Charge correlationID or Woovi charge id.")
    value_cents: Cents | None = Field(None, description="Partial refund amount; omit to refund the full value.")
    correlation_id: str | None = Field(None, max_length=100, description="Idempotency key; generated if omitted.")
    comment: str | None = Field(None, max_length=140)

    @field_validator("charge_id")
    @classmethod
    def _cid(cls, v: str) -> str:
        return safe_id(v, "charge_id")


def _to_datetime(value: date | datetime | None, end_of_day: bool) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.combine(value, time.max if end_of_day else time.min, tzinfo=UTC)


class Page(_Base):
    limit: int = Field(20, ge=1, le=100, description="Items per page (1-100).")
    skip: int = Field(0, ge=0, description="Items to skip; use next_skip from the previous page.")


class DateRange(_Base):
    start: date | datetime | None = Field(None, description="Inclusive start, YYYY-MM-DD or ISO 8601.")
    end: date | datetime | None = Field(None, description="Inclusive end, YYYY-MM-DD or ISO 8601.")

    @model_validator(mode="after")
    def _order(self) -> DateRange:
        s, e = _to_datetime(self.start, False), _to_datetime(self.end, True)
        if s and e and s > e:
            raise ValueError("start must be before end.")
        return self

    def to_query(self) -> dict[str, str]:
        out = {}
        if (s := _to_datetime(self.start, False)) is not None:
            out["start"] = s.isoformat().replace("+00:00", "Z")
        if (e := _to_datetime(self.end, True)) is not None:
            out["end"] = e.isoformat().replace("+00:00", "Z")
        return out
