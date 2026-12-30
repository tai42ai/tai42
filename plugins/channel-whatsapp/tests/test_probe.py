"""The probe: the one read it makes per number, and what Meta's answer to it means."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError
from tai42_kit.clients.testing import queued_response
from tai42_kit.time_testing import in_virtual_time

from tai42_channel_whatsapp.probe import read_credential, start_probe

from .conftest import ACCESS_TOKEN, CONNECTION_ID, PHONE_NUMBER_ID, FakeHttpx, FakeRedis, _StubApp, make_connection

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_ERRORED_ID = "00000000-0000-4000-8000-000000000002"
_LATER_ID = "00000000-0000-4000-8000-000000000003"


def _refused(code: int, message: str, status: int = 400) -> httpx.Response:
    return queued_response(status, json={"error": {"code": code, "message": message}})


async def test_a_standing_token_is_read_as_the_numbers_id(fake_httpx: FakeHttpx):
    fake_httpx.get_responses.append(queued_response(200, json={"id": PHONE_NUMBER_ID}))

    assert await read_credential(make_connection()) is None

    assert fake_httpx.get_calls == [
        {
            "url": f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}",
            "params": {"fields": "id"},
            "headers": {"Authorization": f"Bearer {ACCESS_TOKEN}"},
        }
    ]


@pytest.mark.parametrize("code", [0, 190])
async def test_metas_refusal_of_the_token_is_answered_in_its_text(fake_httpx: FakeHttpx, code: int):
    fake_httpx.get_responses.append(_refused(code, "the token has expired", 401))

    assert await read_credential(make_connection()) == "the token has expired"


@pytest.mark.parametrize(
    "failure", [_refused(100, "unsupported get request"), _refused(2, "try later", 503), httpx.ConnectError("no route")]
)
async def test_any_other_failure_raises(fake_httpx: FakeHttpx, failure: httpx.Response | Exception):
    fake_httpx.get_responses.append(failure)

    with pytest.raises(ChannelDeliveryError):
        await read_credential(make_connection())


@in_virtual_time
async def test_a_tick_leased_in_the_channels_store_writes_a_refusal_alone(
    stub_app: _StubApp, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    connectors = stub_app.connectors
    connectors.hold(make_connection(_ERRORED_ID, "10000000000002", state="error"))
    connectors.hold(make_connection(_LATER_ID, "10000000000003"))
    fake_httpx.get_responses += [_refused(190, "the token has expired", 401), httpx.ConnectError("no route")]
    ended = len(stub_app.lifecycle.periodic_loops)

    with caplog.at_level(logging.ERROR):
        start_probe()
        await asyncio.sleep(stub_app.channels.probe_interval + 1)
    for cancel in stub_app.lifecycle.periodic_loops[ended:]:
        await cancel()

    assert fake_redis.ttls["channel:whatsapp:probe"] == stub_app.channels.probe_interval
    assert [call["url"].rsplit("/", 1)[-1] for call in fake_httpx.get_calls] == [PHONE_NUMBER_ID, "10000000000003"]
    assert connectors.error_writes == [(CONNECTION_ID, "the token has expired")]
    assert _LATER_ID in caplog.text
