"""The probe of the connected bots: one read each, and only Telegram's refusal of a token is written."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.conversations.connection_probe import start_connection_probe

from tai42_channel_telegram.connections import CONNECTOR_ID
from tai42_channel_telegram.correlation import redis_ctx
from tai42_channel_telegram.probe import token_refusal

from .conftest import _TOKEN, CONNECTION_ID, StubConnectors

_OTHER_ID = "0b7e4b5e-1111-4a6b-9c55-000000000002"
_UNAUTHORIZED = {"ok": False, "error_code": 401, "description": "Unauthorized"}


async def test_a_token_telegram_takes_is_no_refusal(http_recorder, connectors: StubConnectors):
    assert await token_refusal(connectors.connections[CONNECTION_ID]) is None
    (request,) = http_recorder.requests
    assert str(request.url) == f"https://api.telegram.org/bot{_TOKEN}/getMe"
    assert json.loads(request.content) == {}


@pytest.mark.parametrize("status", [200, 401])
async def test_a_permanent_answer_is_the_tokens_refusal(http_recorder, connectors: StubConnectors, status: int):
    http_recorder.responder = lambda request: httpx.Response(status, json=_UNAUTHORIZED)
    assert await token_refusal(connectors.connections[CONNECTION_ID]) == "Unauthorized"


async def test_a_transient_answer_raises(http_recorder, connectors: StubConnectors):
    http_recorder.responder = lambda request: httpx.Response(502, text="bad gateway")
    with pytest.raises(ChannelDeliveryError) as excinfo:
        await token_refusal(connectors.connections[CONNECTION_ID])
    assert excinfo.value.retryable is True


async def test_one_process_probes_an_interval_and_only_a_refusal_is_written(
    stub_app, fake_redis, http_recorder, connectors: StubConnectors, monkeypatch: pytest.MonkeyPatch
):
    connectors.connect("222", "222:refused-token", _OTHER_ID)
    monkeypatch.setattr(stub_app.channels, "probe_interval", 0)
    monkeypatch.setattr(stub_app.lifecycle, "periodic_loops", [])
    done = asyncio.Event()

    def responder(request: httpx.Request) -> httpx.Response:
        if "222:refused-token" in str(request.url):
            done.set()
            return httpx.Response(401, json=_UNAUTHORIZED)
        return httpx.Response(503, text="unavailable")

    http_recorder.responder = responder
    for _ in range(2):
        start_connection_probe(CONNECTOR_ID, redis_ctx, token_refusal)
    await asyncio.wait_for(done.wait(), 5)
    while not connectors.errors:
        await asyncio.sleep(0)
    for cancel in stub_app.lifecycle.periodic_loops:
        await cancel()

    assert len(http_recorder.requests) == 2
    assert connectors.errors == [(_OTHER_ID, "Unauthorized")]
    assert "channel:telegram:probe" in fake_redis.store
