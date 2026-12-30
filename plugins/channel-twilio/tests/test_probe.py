"""The probe of the numbers' connections: whose account each read asks for, and what its answer writes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator

import httpx
import pytest
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.time_testing import in_virtual_time

from tai42_channel_twilio.probe import start_probe

pytestmark = pytest.mark.usefixtures("twilio_env")

SECOND_ID = "00000000-0000-4000-8000-000000000002"
ACCOUNTS = "https://api.twilio.com/2010-04-01/Accounts"
LEASE = "channel:twilio:probe"
INTERVAL = 10
# Past the first tick, before the second.
ONE_TICK = 15


@pytest.fixture
def lifecycle(stub_app, connectors) -> Iterator[RecordingLifecycle]:
    """The loops the probe registers, over the default connection and a second account's."""
    connectors.connect(SECOND_ID, "whatsapp:+15550000009", account_sid="AC2", auth_token="second-token")
    stub_app.channels.probe_interval = INTERVAL
    registered, stub_app.lifecycle = stub_app.lifecycle, RecordingLifecycle()
    yield stub_app.lifecycle
    stub_app.lifecycle = registered


async def _run_one_tick(lifecycle: RecordingLifecycle, starts: int = 1) -> None:
    for _ in range(starts):
        await start_probe()
    await asyncio.sleep(ONE_TICK)
    loops: list[Callable[[], Awaitable[None]]] = lifecycle.periodic_loops
    assert len(loops) == starts
    for cancel in loops:
        await cancel()


@in_virtual_time
async def test_a_tick_reads_each_account_under_its_own_credential(fake_httpx, fake_redis, connectors, lifecycle):
    fake_httpx.responses += [httpx.Response(200, json={}), httpx.Response(200, json={})]

    await _run_one_tick(lifecycle)

    assert fake_httpx.calls == [
        {
            "url": f"{ACCOUNTS}/ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx.json",
            "auth": ("ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "testtoken"),
        },
        {"url": f"{ACCOUNTS}/AC2.json", "auth": ("AC2", "second-token")},
    ]
    assert connectors.errors == []
    assert fake_redis.ttls[LEASE] == INTERVAL


@in_virtual_time
async def test_one_of_two_processes_reads_in_an_interval(fake_httpx, fake_redis, lifecycle):
    fake_httpx.responses += [httpx.Response(200, json={}), httpx.Response(200, json={})]

    await _run_one_tick(lifecycle, starts=2)

    assert len(fake_httpx.calls) == 2


@in_virtual_time
async def test_a_refused_credential_is_written_once_with_twilios_text(fake_httpx, fake_redis, connectors, lifecycle):
    fake_httpx.responses += [
        httpx.Response(200, json={}),
        httpx.Response(401, json={"code": 20003, "message": "Authenticate"}),
    ]

    await _run_one_tick(lifecycle)

    assert connectors.errors == [(SECOND_ID, "code=20003 message='Authenticate'")]


@in_virtual_time
async def test_any_other_failure_is_logged_and_the_next_account_is_read(
    fake_httpx, fake_redis, connectors, lifecycle, caplog
):
    fake_httpx.responses += [httpx.Response(503, text="unavailable"), httpx.Response(200, json={})]

    with caplog.at_level(logging.ERROR):
        await _run_one_tick(lifecycle)

    assert [call["url"] for call in fake_httpx.calls][-1] == f"{ACCOUNTS}/AC2.json"
    assert connectors.errors == []
    assert "could not be read" in caplog.text


@in_virtual_time
async def test_a_connection_in_error_is_not_read(fake_httpx, fake_redis, connectors, lifecycle):
    connectors.refuse(SECOND_ID, "refused before")
    fake_httpx.responses.append(httpx.Response(200, json={}))

    await _run_one_tick(lifecycle)

    assert len(fake_httpx.calls) == 1


@in_virtual_time
async def test_the_registered_cancel_ends_the_loop(fake_httpx, fake_redis, lifecycle):
    await start_probe()
    (cancel,) = lifecycle.periodic_loops
    await cancel()
    await asyncio.sleep(3 * INTERVAL)

    assert fake_httpx.calls == []
