"""The connections' probe loop: its lease, what each outcome of a read writes, and what never ends it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import fakeredis
import pytest
from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import (
    ConnectionCredential,
    ConnectionFacts,
    ConnectionRefusal,
    ConnectionState,
    ResolvedConnection,
)

from tai42_kit.conversations.connection_probe import start_connection_probe
from tai42_kit.conversations.testing import StubChannels
from tai42_kit.plugins.testing import RecordingLifecycle
from tai42_kit.time_testing import in_virtual_time

CONNECTOR = "relay"
LEASE = "channel:relay:probe"
FIRST = "00000000-0000-4000-8000-000000000001"
SECOND = "00000000-0000-4000-8000-000000000002"
# On the virtual clock only a wait takes time: with none, the next tick would come at the lease's very last instant.
_LISTING_SECONDS = 0.01
_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _facts(connection_id: str, state: ConnectionState = "connected") -> ConnectionFacts:
    return ConnectionFacts(
        owner="alice",
        connection_id=connection_id,
        connector_id=CONNECTOR,
        connector_display_name="Relay",
        way="token",
        kind="form",
        state=state,
        state_text="refused before" if state == "error" else None,
        single=None,
        created_at=_AT,
        credential_written_at=_AT,
    )


def _resolved(connection_id: str) -> ResolvedConnection:
    return ResolvedConnection(
        id=connection_id,
        connector_id=CONNECTOR,
        connector_display_name="Relay",
        way="token",
        kind="form",
        owner="alice",
        shared=False,
        enabled_sub_services=[],
        single=None,
        created_at=_AT,
        credential_written_at=_AT,
        credential=ConnectionCredential(),
    )


class _Connectors:
    """The ``connectors`` facet's reads and its error writer, over the connections a test lists."""

    def __init__(self) -> None:
        self.listed = [_facts(FIRST), _facts(SECOND)]
        self.answers: dict[str, ResolvedConnection | ConnectionRefusal | None] = {
            FIRST: _resolved(FIRST),
            SECOND: _resolved(SECOND),
        }
        self.list_error: Exception | None = None
        self.write_failure: Exception | None = None
        self.listings: list[str] = []
        self.errors: list[tuple[str, str]] = []

    async def list_connections(self, connector_id: str) -> list[ConnectionFacts]:
        self.listings.append(connector_id)
        await asyncio.sleep(_LISTING_SECONDS)
        if self.list_error is not None:
            raise self.list_error
        return self.listed

    async def resolve_by_id(self, connection_id: str) -> ResolvedConnection | ConnectionRefusal | None:
        return self.answers[connection_id]

    async def write_error(self, connection_id: str, text: str) -> None:
        self.errors.append((connection_id, text))
        if self.write_failure is not None:
            raise self.write_failure


class _Vendor:
    """The plugin's read: each connection stands, but those a test gave a refusal or a failure."""

    def __init__(self) -> None:
        self.outcomes: dict[str, str | Exception] = {}
        self.reads: list[tuple[float, str]] = []

    async def read(self, connection: ResolvedConnection) -> str | None:
        self.reads.append((asyncio.get_running_loop().time(), connection.id))
        outcome = self.outcomes.get(connection.id)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def ids(self) -> list[str]:
        return [connection_id for _, connection_id in self.reads]


class _Probe:
    def __init__(self) -> None:
        self.channels = StubChannels()
        self.channels.probe_interval = 10
        self.connectors = _Connectors()
        self.lifecycle = RecordingLifecycle()
        self.vendor = _Vendor()
        self.store = fakeredis.FakeServer()

    @asynccontextmanager
    async def open_redis(self) -> AsyncIterator[Any]:
        client = fakeredis.FakeAsyncRedis(server=self.store, decode_responses=True)
        try:
            yield client
        finally:
            await client.aclose()

    def start(self) -> None:
        start_connection_probe(CONNECTOR, self.open_redis, self.vendor.read)

    async def end(self) -> None:
        for cancel in self.lifecycle.periodic_loops:
            await cancel()


@pytest.fixture
def probe() -> Iterator[_Probe]:
    probe = _Probe()
    app = SimpleNamespace(channels=probe.channels, connectors=probe.connectors, lifecycle=probe.lifecycle)
    with tai42_app.bound(app):
        yield probe


def _logged(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level]


@in_virtual_time
async def test_each_interval_reads_every_connected_connection_once(probe: _Probe) -> None:
    probe.start()
    await asyncio.sleep(9)
    assert probe.vendor.reads == []

    await asyncio.sleep(16)
    await probe.end()

    assert probe.connectors.listings == [CONNECTOR, CONNECTOR]
    assert probe.vendor.ids() == [FIRST, SECOND, FIRST, SECOND]
    assert probe.connectors.errors == []


@in_virtual_time
async def test_a_connection_not_connected_is_not_read(probe: _Probe) -> None:
    probe.connectors.listed = [_facts(FIRST, "error"), _facts(SECOND)]
    probe.start()
    await asyncio.sleep(15)
    await probe.end()

    assert probe.vendor.ids() == [SECOND]


@in_virtual_time
async def test_a_refused_credential_is_written_with_the_vendors_text(probe: _Probe) -> None:
    probe.vendor.outcomes[FIRST] = "the token was revoked"
    probe.start()
    await asyncio.sleep(15)
    await probe.end()

    assert probe.connectors.errors == [(FIRST, "the token was revoked")]
    assert probe.vendor.ids() == [FIRST, SECOND]


def test_a_failed_read_is_logged_and_the_next_connection_is_read(
    probe: _Probe, caplog: pytest.LogCaptureFixture
) -> None:
    probe.vendor.outcomes[FIRST] = ConnectionError("no route to the vendor")

    @in_virtual_time
    async def scenario() -> None:
        probe.start()
        await asyncio.sleep(15)
        await probe.end()

    scenario()

    assert probe.vendor.ids() == [FIRST, SECOND]
    assert probe.connectors.errors == []
    assert [FIRST in line for line in _logged(caplog, logging.ERROR)] == [True]


def test_a_refusal_that_cannot_be_written_is_logged_and_the_next_connection_is_read(
    probe: _Probe, caplog: pytest.LogCaptureFixture
) -> None:
    probe.vendor.outcomes[FIRST] = "the token was revoked"
    probe.connectors.write_failure = RuntimeError("the store is down")

    @in_virtual_time
    async def scenario() -> None:
        probe.start()
        await asyncio.sleep(15)
        await probe.end()

    scenario()

    assert probe.vendor.ids() == [FIRST, SECOND]
    assert [FIRST in line for line in _logged(caplog, logging.ERROR)] == [True]


@pytest.mark.parametrize(
    ("answer", "level", "said"),
    [
        (ConnectionRefusal("the connector is not open to its owner"), logging.WARNING, "not open to its owner"),
        (None, logging.INFO, "was removed"),
    ],
)
def test_a_connection_the_platform_does_not_serve_is_logged_and_not_read(
    probe: _Probe,
    caplog: pytest.LogCaptureFixture,
    answer: ConnectionRefusal | None,
    level: int,
    said: str,
) -> None:
    caplog.set_level(logging.INFO, logger="tai42_kit.conversations.connection_probe")
    probe.connectors.answers[FIRST] = answer

    @in_virtual_time
    async def scenario() -> None:
        probe.start()
        await asyncio.sleep(15)
        await probe.end()

    scenario()

    assert probe.vendor.ids() == [SECOND]
    assert probe.connectors.errors == []
    assert [said in line and FIRST in line for line in _logged(caplog, level)] == [True]


def test_a_failed_tick_is_logged_and_the_next_one_runs(probe: _Probe, caplog: pytest.LogCaptureFixture) -> None:
    probe.connectors.list_error = RuntimeError("the store is down")

    @in_virtual_time
    async def scenario() -> None:
        probe.start()
        await asyncio.sleep(15)
        probe.connectors.list_error = None
        await asyncio.sleep(10)
        await probe.end()

    scenario()

    assert probe.vendor.ids() == [FIRST, SECOND]
    assert [CONNECTOR in line for line in _logged(caplog, logging.ERROR)] == [True]


@in_virtual_time
async def test_a_held_lease_skips_the_tick(probe: _Probe) -> None:
    async with probe.open_redis() as redis:
        await redis.set(LEASE, "1", ex=15)
    probe.start()
    await asyncio.sleep(12)
    assert probe.connectors.listings == []

    await asyncio.sleep(10)
    await probe.end()

    assert probe.vendor.ids() == [FIRST, SECOND]


@in_virtual_time
async def test_two_processes_probe_once_per_interval_between_them(probe: _Probe) -> None:
    probe.start()
    await asyncio.sleep(3)
    probe.start()
    await asyncio.sleep(12)
    await probe.end()

    assert probe.vendor.ids() == [FIRST, SECOND]


@in_virtual_time
async def test_the_lease_lasts_the_interval(probe: _Probe) -> None:
    probe.start()
    await asyncio.sleep(12)
    async with probe.open_redis() as redis:
        assert await redis.ttl(LEASE) == 8
    await probe.end()


@in_virtual_time
async def test_the_interval_is_read_again_at_each_tick(probe: _Probe) -> None:
    probe.start()
    await asyncio.sleep(5)
    probe.channels.probe_interval = 30
    await asyncio.sleep(50)
    await probe.end()

    assert [round(at) for at, connection_id in probe.vendor.reads if connection_id == FIRST] == [10, 40]


@in_virtual_time
async def test_the_handed_over_cancel_ends_the_loop(probe: _Probe) -> None:
    probe.start()
    (cancel,) = probe.lifecycle.periodic_loops
    (task,) = [task for task in asyncio.all_tasks() if task.get_name() == f"tai-channel-probe-{CONNECTOR}"]
    await asyncio.sleep(1)

    await cancel()

    assert task.cancelled()
    await asyncio.sleep(30)
    assert probe.vendor.reads == []
