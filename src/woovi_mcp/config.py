"""Configuration from environment variables.

Single account (the common case):

    WOOVI_APP_ID=...            # AppID from the Woovi dashboard (API/Plugins)
    WOOVI_BASE_URL=https://api.woovi-sandbox.com   # default: sandbox

Several accounts (bonus: multi-account):

    WOOVI_ACCOUNTS=store,events
    WOOVI_STORE_APP_ID=...
    WOOVI_EVENTS_APP_ID=...
    WOOVI_EVENTS_BASE_URL=https://api.woovi.com    # optional per account
    WOOVI_DEFAULT_ACCOUNT=store                    # optional, first one otherwise

The AppID is read here once and lives only inside the HTTP client. Nothing in this
module is ever serialized into a tool response (`AccountConfig.__repr__` hides it).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field

SANDBOX_URL = "https://api.woovi-sandbox.com"
PRODUCTION_URL = "https://api.woovi.com"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


class ConfigError(ValueError):
    """Raised at startup with a message that says exactly which variable to set."""


@dataclass(frozen=True)
class AccountConfig:
    name: str
    app_id: str = field(repr=False)
    base_url: str = SANDBOX_URL

    @property
    def is_sandbox(self) -> bool:
        return "sandbox" in self.base_url

    def public(self) -> dict[str, object]:
        """What a tool may show about an account: never the AppID."""
        return {"account": self.name, "environment": "sandbox" if self.is_sandbox else "production"}


@dataclass(frozen=True)
class Settings:
    accounts: dict[str, AccountConfig]
    default_account: str
    timeout_s: float = 15.0
    max_retries: int = 3
    cache_ttl_s: float = 30.0
    mask_pii: bool = True
    webhook_hmac_secret: str | None = field(default=None, repr=False)
    webhook_public_key: str | None = field(default=None, repr=False)
    log_level: str = "INFO"

    def account(self, name: str | None) -> AccountConfig:
        key = (name or self.default_account).strip().lower()
        if key not in self.accounts:
            known = ", ".join(sorted(self.accounts))
            raise ConfigError(f"Unknown account '{name}'. Configured accounts: {known}.")
        return self.accounts[key]


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _url(value: str | None) -> str:
    url = (value or SANDBOX_URL).strip().rstrip("/")
    if not url.startswith("https://"):
        raise ConfigError(f"Base URL must use https:// (got {url!r}).")
    return url


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    accounts: dict[str, AccountConfig] = {}

    names = [n.strip().lower() for n in env.get("WOOVI_ACCOUNTS", "").split(",") if n.strip()]
    for name in names:
        if not _NAME.match(name):
            raise ConfigError(f"Invalid account name {name!r}: use lowercase letters, digits and _.")
        prefix = f"WOOVI_{name.upper()}_"
        app_id = env.get(prefix + "APP_ID", "").strip()
        if not app_id:
            raise ConfigError(f"Account '{name}' is listed in WOOVI_ACCOUNTS but {prefix}APP_ID is not set.")
        accounts[name] = AccountConfig(name, app_id, _url(env.get(prefix + "BASE_URL")))

    if env.get("WOOVI_APP_ID", "").strip():
        accounts.setdefault(
            "default", AccountConfig("default", env["WOOVI_APP_ID"].strip(), _url(env.get("WOOVI_BASE_URL")))
        )
    if not accounts:
        raise ConfigError(
            "No Woovi account configured. Set WOOVI_APP_ID (and optionally WOOVI_BASE_URL), "
            "or WOOVI_ACCOUNTS with WOOVI_<NAME>_APP_ID for each account. See .env.example."
        )

    default = env.get("WOOVI_DEFAULT_ACCOUNT", "").strip().lower() or next(iter(accounts))
    if default not in accounts:
        raise ConfigError(f"WOOVI_DEFAULT_ACCOUNT={default!r} is not one of: {', '.join(accounts)}.")

    return Settings(
        accounts=accounts,
        default_account=default,
        timeout_s=float(env.get("WOOVI_TIMEOUT_SECONDS", "15")),
        max_retries=int(env.get("WOOVI_MAX_RETRIES", "3")),
        cache_ttl_s=float(env.get("WOOVI_CACHE_TTL_SECONDS", "30")),
        mask_pii=_bool(env.get("WOOVI_MASK_PII"), True),
        webhook_hmac_secret=env.get("WOOVI_WEBHOOK_HMAC_SECRET") or None,
        webhook_public_key=env.get("WOOVI_WEBHOOK_PUBLIC_KEY") or None,
        log_level=env.get("WOOVI_LOG_LEVEL", "INFO").upper(),
    )
