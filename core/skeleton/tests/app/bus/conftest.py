"""Shared fixtures, builders, and pub/sub doubles for the worker-bus tests.

The bus is exercised over a real Redis pub/sub model — a shared ``fakeredis``
``FakeServer`` behind the bus's ``client_ctx`` seam. ``fakeredis`` genuinely models
pub/sub delivery, key TTL expiry, the compare-token ``EVAL`` claim scripts (so
missing-vs-departed is decided by a real slot claim and generation counter, not a stub), and
connection drops (``server.connected = False`` raises the same ``ConnectionError``
the real client does), so the reconnect, claim, and departed paths are driven, not
mocked away.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import pytest
from fakeredis import aioredis
from redis.exceptions import ConnectionError as RedisConnectionError
from tai42_contract.errors import ClientDisconnectedError
from tai42_kit.clients.impl.redis import KitAsyncRedis
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

import tai42_skeleton.app.bus as bus_module
from tai42_skeleton.app.bus import WorkerBus, WorkerIdentity, WorkerKind, WorkerState
from tai42_skeleton.app.bus.subscribe import OpApplier, OpFailurePayload
from tai42_skeleton.app.bus_settings import BusRedisSettings, BusSettings
from tai42_skeleton.config.deployment_env import published_env_readers
from tai42_skeleton.utils.tasks import cancel_and_wait

from ..._fakes.client_ctx import client_ctx_on_server
from ..._fakes.kit_redis import KitFakeRedis


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def wire_bus_client(monkeypatch: pytest.MonkeyPatch, server: fakeredis.FakeServer) -> None:
    """Route the bus's ``client_ctx`` to a fresh fake handle on the shared server."""

    monkeypatch.setattr(bus_module, "client_ctx", client_ctx_on_server(server))


@pytest.fixture
def wire_pooled_bus_client(monkeypatch: pytest.MonkeyPatch, server: fakeredis.FakeServer) -> None:
    """Route the bus's ``client_ctx`` through a handle that models the REAL pooled
    wrapper, not the raw driver: a severed connection inside the body surfaces as
    ``ClientDisconnectedError``, because ``tai42_kit``'s ``client_ctx`` evicts the dead
    client and re-raises the disconnection wrapped in that type. This is the exact shape
    a live bus-Redis outage takes; the raw-``ConnectionError`` fixture bypasses the
    wrapper and so never exercises the wrapped transport path.
    """

    @asynccontextmanager
    async def fake_ctx(client_cls, settings=None, *, fresh=False, **kwargs) -> AsyncIterator[KitFakeRedis]:
        client = KitFakeRedis(server=server, decode_responses=True)
        try:
            yield client
        except RedisConnectionError as exc:
            raise ClientDisconnectedError(
                f"{type(client).__name__} disconnected and was removed from the cache. "
                f"Retry the operation to create a new client. (Original error: {exc})"
            ) from exc
        finally:
            with contextlib.suppress(Exception):
                await client.aclose()

    monkeypatch.setattr(bus_module, "client_ctx", fake_ctx)


def make_settings(namespace: str = "tai", **over: float) -> BusSettings:
    """Bus settings whose heartbeat TTL, unless ``over`` names one, outlasts any test: no host's stall lapses a life."""
    return BusSettings(
        redis=BusRedisSettings(redis_url="redis://fake"),
        namespace=namespace,
        apply_timeout=over.get("apply_timeout", 0.3),
        heartbeat_ttl=over.get("heartbeat_ttl", WAIT_TIMEOUT_S),
    )


_pub_counter = itertools.count(1)


def make_bus(
    namespace: str = "tai", kind: WorkerKind = WorkerKind.serve, *, drain: float | None = None, **over: float
) -> WorkerBus:
    """A test bus whose process declared ``drain`` as its exit drain (none by default)."""
    bus = WorkerBus(
        make_settings(namespace, **over),
        kind=kind,
        exit_drain=lambda: drain,
        reconnect_backoff_initial=0.02,
        reconnect_backoff_max=0.05,
    )
    # In production a bus that publishes is always a claimed member (it subscribed at
    # boot). A pure-publisher test bus never subscribes, so give it a distinct pre-mint
    # identity to name itself on the wire — it can never collide with a claimed
    # ``{kind}-{n}`` slot, and a bus that DOES subscribe re-mints a real claim on entry.
    bus._identity = WorkerIdentity(name=f"{kind.value}-pub{next(_pub_counter)}", kind=kind, pid=1, generation=1)
    return bus


# The bus each subscriber task :func:`_start` spawned runs, so :func:`_stop` ends that bus's
# census life after its subscription, as the process's stop does.
_SUBSCRIBED: dict[asyncio.Task[None], WorkerBus] = {}


def _start(
    bus: WorkerBus,
    callback: OpApplier,
    on_ready: Callable[[], Awaitable[None]] | None = None,
    *,
    failure_payload: OpFailurePayload | None = None,
) -> asyncio.Task[None]:
    """Start ``bus``'s subscription as a task :func:`_stop` stops the way the process's stop does."""
    task = asyncio.create_task(bus.subscribe(callback, on_ready, failure_payload=failure_payload))
    _SUBSCRIBED[task] = bus
    return task


async def _spawn_subscriber(
    bus: WorkerBus,
    callback: OpApplier,
    *,
    failure_payload: OpFailurePayload | None = None,
) -> tuple[asyncio.Task[None], WorkerIdentity]:
    """Start a subscriber and wait until it is counted READY in the census (slot
    claimed, self-resync fired, presence written ready), so a subsequent whole-fleet
    publish is guaranteed to include it as expected."""
    ready = asyncio.Event()

    async def on_ready() -> None:
        ready.set()

    task = _start(bus, callback, on_ready, failure_payload=failure_payload)
    await asyncio.wait_for(ready.wait(), timeout=WAIT_TIMEOUT_S)

    async def _counted() -> bool:
        return any(row.name == bus.identity.name and row.state == WorkerState.ready for row in await bus.census())

    await poll_until(_counted)
    return task, bus.identity


async def _stop(*tasks: asyncio.Task[None]) -> None:
    """Stop each worker as its process's stop does: cancel the subscription, then end the census life.

    A task :func:`_start` did not start has no bus on record, so only its cancel runs.
    """
    await asyncio.gather(*(cancel_and_wait(task) for task in tasks))
    for task in tasks:
        bus = _SUBSCRIBED.pop(task, None)
        if bus is not None:
            await bus.leave_census()


async def _register_bare_presence(
    server: fakeredis.FakeServer,
    settings: BusSettings,
    name: str,
    kind: WorkerKind,
    ttl_ms: int | None,
    state: WorkerState = WorkerState.ready,
) -> None:
    """Write a presence key with no live subscriber behind it (models a worker that
    is counted by the census but will not reply).

    The life behind the row holds its slot claim, with the row's TTL, at generation 1, as a
    live worker's claim does; :func:`_end_life` ends it.
    """
    client: Any = aioredis.FakeRedis(server=server, decode_responses=True)
    now = "2026-01-01T00:00:00+00:00"
    value = json.dumps(
        {
            "kind": kind.value,
            "pid": 4,
            "generation": 1,
            "joined_at": now,
            "beat_at": now,
            "state": state.value,
            "deployment_keys": [],
            "env_readers": published_env_readers().digest,
            "drain_seconds": None,
        }
    )
    await client.set(settings.slot_key(name), f"claim-of-{name}", px=ttl_ms)
    await client.set(settings.gen_key(name), 1)
    await client.set(settings.presence_key(name), value, px=ttl_ms)
    # The census reads names from the presence index, so a bare presence key is only
    # counted once its name is a member — exactly as a live subscriber's atomic write registers it.
    await client.sadd(settings.presence_index, name)
    await client.aclose()


async def _drop_presence(server: fakeredis.FakeServer, settings: BusSettings, name: str) -> None:
    """Delete a presence key out from under the census, leaving its slot claim — the row's TTL
    fading during the publisher's local apply, as publish's own census would see it."""
    client = KitFakeRedis(server=server, decode_responses=True)
    await client.delete(settings.presence_key(name))
    await client.aclose()


async def _end_life(server: fakeredis.FakeServer, settings: BusSettings, name: str) -> None:
    """End the life :func:`_register_bare_presence` wrote, as a stop does: release its claim, delete its row."""
    client: Any = aioredis.FakeRedis(server=server, decode_responses=True)
    await client.delete(settings.slot_key(name), settings.presence_key(name))
    await client.srem(settings.presence_index, name)
    await client.aclose()


def _make_nonmember_bus(kind: WorkerKind = WorkerKind.serve) -> WorkerBus:
    """A bus re-derived to a fork child's NON-MEMBER identity: {parent}/fork-{pid},
    generation 0, member False — it claims nothing and registers no presence."""
    bus = make_bus(kind=kind)
    parent = bus.identity
    bus._identity = WorkerIdentity(
        name=f"{parent.name}/fork-{os.getpid()}", kind=kind, pid=os.getpid(), generation=0, member=False
    )
    return bus


async def _noop_op(_op: dict, *, deadline: float) -> None:
    return None


class _FramePubsub:
    """A pubsub that yields a fixed queue of pre-built reply frames, then, as a quiet
    subscription does, waits out each poll's ``timeout`` and gives None — so the collect
    gates can be driven with crafted (name, generation, op_id) frames."""

    def __init__(self, frames: list) -> None:
        self._frames = list(frames)

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.0) -> dict | None:
        if self._frames:
            return {"data": json.dumps(self._frames.pop(0))}
        await asyncio.sleep(timeout)
        return None


class _RaisingPubsub:
    """A pubsub whose poll raises a transport error, modelling a blip mid-collection."""

    async def get_message(self, ignore_subscribe_messages: bool = True, timeout: float = 0.0) -> dict | None:
        raise RedisConnectionError("reply collection blip")


class _RecordingPipeline:
    """Wraps a real fakeredis pipeline and records every queued command name, so a test
    can assert the presence write and its index SADD ride ONE pipeline."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.commands: list[str] = []

    def __getattr__(self, name: str) -> object:
        real = getattr(self.inner, name)
        if name == "execute":
            return real
        if callable(real):

            def _record(*args: object, **kwargs: object) -> object:
                self.commands.append(name)
                return real(*args, **kwargs)

            return _record
        return real


class _RecordingRedis:
    """Wraps a fakeredis handle, recording every top-level attribute reached and every
    pipeline opened — so a test can prove the census never touches ``scan_iter`` /
    ``scan`` / ``keys`` and that the presence write queues one pipeline."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.touched: set[str] = set()
        self.pipelines: list[_RecordingPipeline] = []

    def pipeline(self, *args: object, **kwargs: object) -> _RecordingPipeline:
        self.touched.add("pipeline")
        rec = _RecordingPipeline(self.inner.pipeline(*args, **kwargs))
        self.pipelines.append(rec)
        return rec

    def __getattr__(self, name: str) -> object:
        self.touched.add(name)
        return getattr(self.inner, name)


@pytest.fixture
def recording_bus_client(monkeypatch: pytest.MonkeyPatch, server: fakeredis.FakeServer) -> list[_RecordingRedis]:
    """Route the bus's ``client_ctx`` to recording handles and hand the test the list of
    handles opened, so it can assert which commands the census did and did not issue."""
    clients: list[_RecordingRedis] = []

    @asynccontextmanager
    async def fake_ctx(client_cls, settings=None, *, fresh=False, **kwargs) -> AsyncIterator[_RecordingRedis]:
        inner = KitFakeRedis(server=server, decode_responses=True)
        rec = _RecordingRedis(inner)
        clients.append(rec)
        try:
            yield rec
        finally:
            await inner.aclose()

    monkeypatch.setattr(bus_module, "client_ctx", fake_ctx)
    return clients


def record_client_opens(
    monkeypatch: pytest.MonkeyPatch, server: fakeredis.FakeServer, record: Callable[[bool], object]
) -> None:
    """Route the bus's ``client_ctx`` to clients on ``server``, calling ``record`` with each open's ``fresh``."""

    @asynccontextmanager
    async def opened(client_cls, settings=None, *, fresh: bool = False, **kw) -> AsyncIterator[KitFakeRedis]:
        record(fresh)
        client = KitFakeRedis(server=server, decode_responses=True)
        try:
            yield client
        finally:
            await client.aclose()

    monkeypatch.setattr(bus_module, "client_ctx", opened)


def record_pubsubs(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every pub/sub handle a fake bus client opens, in open order."""
    pubsubs: list[Any] = []
    kit_pubsub = KitAsyncRedis.pubsub

    def recording_pubsub(self: KitAsyncRedis, **kwargs: Any) -> Any:
        pubsub = kit_pubsub(self, **kwargs)
        pubsubs.append(pubsub)
        return pubsub

    monkeypatch.setattr(KitFakeRedis, "pubsub", recording_pubsub)
    return pubsubs
