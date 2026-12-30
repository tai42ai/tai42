"""A bus worker that restarts while another process asks it: its new life claims the slot, and joins when told to."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import pytest
from tai42_contract.backend import PROCESS_PRELUDE_ENV
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

import tai42_skeleton.app.bus as bus_package
from tai42_skeleton.app.bus import WorkerBus, WorkerIdentity, WorkerKind, WorkerState
from tai42_skeleton.app.bus.models import heartbeat_interval
from tai42_skeleton.app.bus_settings import BusRedisSettings, BusSettings
from tai42_skeleton.utils.tasks import cancel_and_wait

from .client_ctx import client_ctx_on_server

# The seconds an ask is awaited for: far past the first read of the asked life.
APPLY_TIMEOUT_S = 10.0 * WAIT_TIMEOUT_S
FIRST_LIFE_READ_S = heartbeat_interval(WAIT_TIMEOUT_S)


def _bus(kind: WorkerKind) -> WorkerBus:
    settings = BusSettings(
        redis=BusRedisSettings(redis_url="redis://fake"),
        apply_timeout=APPLY_TIMEOUT_S,
        heartbeat_ttl=WAIT_TIMEOUT_S,
    )
    return WorkerBus(settings, kind=kind, exit_drain=lambda: None)


class RestartedWorker:
    """A worker of ``kind`` on a real bus, and ``asker``, another process's bus that addresses it.

    Every op the worker's joined life receives is answered applied, with a reload's clean statement.
    """

    def __init__(self, kind: WorkerKind) -> None:
        self.asker = _bus(WorkerKind.serve)
        # It publishes and never subscribes, so it names itself with no claimed slot.
        self.asker._identity = WorkerIdentity(name="serve-asker", kind=WorkerKind.serve, pid=1, generation=1)
        self._kind = kind
        self._life = _bus(kind)
        self._subscription: asyncio.Task[None] | None = None

    @property
    def identity(self) -> WorkerIdentity:
        """The identity of the worker's life now."""
        return self._life.identity

    async def join_fleet(self) -> None:
        """Subscribe the worker's life now and wait until the census reads it ready."""

        async def clean(_op: dict[str, Any], *, deadline: float) -> dict[str, Any]:
            return {"status": "ok", "awaiting_respawn": []}

        self._subscription = asyncio.create_task(self._life.subscribe(clean))

        async def ready() -> bool:
            return any(row.state is WorkerState.ready for row in await self.asker.census())

        await poll_until(ready)

    async def restart(self) -> None:
        """End the worker's life as its process's stop does; a new life claims the slot and does not join."""
        await self.end()
        self._life = _bus(self._kind)
        await self._life.begin_life()

    async def end(self) -> None:
        """End the worker's life now."""
        if self._subscription is not None:
            await cancel_and_wait(self._subscription)
            self._subscription = None
        await self._life.leave_census()


@asynccontextmanager
async def restarted_worker(monkeypatch: pytest.MonkeyPatch, kind: WorkerKind) -> AsyncIterator[RestartedWorker]:
    """A joined :class:`RestartedWorker` whose buses share one in-process Redis server.

    The heartbeats run on the test's own loop, so a virtual clock moves them with everything else.
    """
    monkeypatch.setenv(PROCESS_PRELUDE_ENV, "gevent")
    monkeypatch.setattr(bus_package, "client_ctx", client_ctx_on_server(fakeredis.FakeServer()))
    worker = RestartedWorker(kind)
    try:
        await worker.join_fleet()
        yield worker
    finally:
        await worker.end()
