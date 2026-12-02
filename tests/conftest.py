from __future__ import annotations

import pytest

from woovi_mcp.config import load_settings
from woovi_mcp.fake import APP_ID, FakeWoovi
from woovi_mcp.server import build_server
from woovi_mcp.woovi import WooviClient


async def no_sleep(_: float) -> None:
    return None


@pytest.fixture
def fake() -> FakeWoovi:
    return FakeWoovi()


@pytest.fixture
async def client(fake: FakeWoovi):
    async with WooviClient(APP_ID, transport=fake.transport(), sleep=no_sleep) as c:
        yield c


@pytest.fixture
def settings():
    return load_settings({"WOOVI_APP_ID": APP_ID, "WOOVI_WEBHOOK_HMAC_SECRET": "whsec-test"})


@pytest.fixture
def server(fake: FakeWoovi, settings, monkeypatch):
    monkeypatch.setattr("woovi_mcp.woovi.client.asyncio.sleep", no_sleep)
    return build_server(settings, transport=fake.transport())
