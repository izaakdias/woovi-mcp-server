"""PII masking for anything a tool returns to the model.

The model rarely needs a full CPF, phone or e-mail to reason about payments, and anything
returned to it can end up in a chat transcript. With WOOVI_MASK_PII=true (the default),
responses keep just enough to recognize the person (last digits, e-mail domain).
Credentials are always removed, whatever the setting.
"""

from __future__ import annotations

import re
from typing import Any

_ALWAYS_DROP = {"authorization", "appid", "app_id", "apikey", "api_key", "clientsecret", "client_secret"}
_TAX_KEYS = {"taxid", "tax_id", "cpf", "cnpj", "document"}
_PHONE_KEYS = {"phone", "phone_number", "telefone", "cellphone"}
_EMAIL_KEYS = {"email"}


def mask_tax_id(value: str) -> str:
    d = re.sub(r"\D", "", value)
    if len(d) == 11:  # CPF: the format most Brazilian receipts already use
        return f"***.{d[3:6]}.{d[6:9]}-**"
    if len(d) == 14:  # CNPJ identifies a company, keep the root
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/****-**"
    return "***" if d else value


def mask_phone(value: str) -> str:
    d = re.sub(r"\D", "", value)
    if len(d) < 8:
        return "***"
    if d.startswith("55") and len(d) in (12, 13):
        return f"+55 {d[2:4]} *****-{d[-4:]}"
    return f"*****{d[-4:]}"


def mask_email(value: str) -> str:
    if "@" not in value:
        return "***"
    user, domain = value.split("@", 1)
    return f"{user[:1]}***@{domain}"


def redact(obj: Any, *, mask_pii: bool = True) -> Any:
    """Return a copy of `obj` with credentials removed and, if `mask_pii`, PII masked."""
    if isinstance(obj, list):
        return [redact(x, mask_pii=mask_pii) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out: dict[str, Any] = {}
    for key, value in obj.items():
        k = key.lower()
        if k in _ALWAYS_DROP:
            continue
        if mask_pii and isinstance(value, str):
            if k in _TAX_KEYS:
                value = mask_tax_id(value)
            elif k in _PHONE_KEYS:
                value = mask_phone(value)
            elif k in _EMAIL_KEYS:
                value = mask_email(value)
        out[key] = redact(value, mask_pii=mask_pii)
    return out
