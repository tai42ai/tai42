"""The busless fleet lock: one holder at a time of a name across every event loop of the process.

``WorkerBus.local().exclusive(name)`` is the whole fleet's lock when the process is the fleet; two holders on two
event loops (one per thread) never overlap, a wait past the bound raises, and a waiter cancelled mid-wait never
strands the lock.
"""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import (
    WAIT_TIMEOUT_S,
    in_virtual_time,
    park_until,
    poll_until,
    poll_until_blocking,
    wait_reached,
)

from tai42_skeleton.app.bus import exclusive
from tai42_skeleton.app.bus.exclusive import process_exclusive
from tai42_skeleton.app.bus.models import WorkerKind
from tai42_skeleton.app.bus.worker_bus import WorkerBus
from tai42_skeleton.app.bus_settings import BusRedisSettings, BusSettings
from tai42_skeleton.utils import redis_lease
from tai42_skeleton.utils.redis_lease import LeaseWaitExpiredError

from ..._fakes.lock_seeing_its_waiters import LockSeeingItsWaiters


def test_two_holders_on_two_event_loops_never_overlap() -> None:
    bus = WorkerBus.local()
    inside = 0
    most_inside = 0
    count_guard = threading.Lock()

    async def hold() -> None:
        nonlocal inside, most_inside
        for _ in range(5):
            async with bus.exclusive("test-two-loops"):
                with count_guard:
                    inside += 1
                    most_inside = max(most_inside, inside)
                await asyncio.sleep(0.01)
                time.sleep(0.005)
                with count_guard:
                    inside -= 1

    threads = [threading.Thread(target=asyncio.run, args=(hold(),)) for _ in range(2)]
    for thread in threads:
        thread.start()
    poll_until_blocking(lambda: not any(thread.is_alive() for thread in threads))

    assert most_inside == 1


async def test_a_wait_past_the_bound_raises_naming_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = WorkerBus.local()
    monkeypatch.setattr(bus, "_settings", BusSettings(lock_wait_seconds=0.05))

    async with bus.exclusive("test-bound"):
        with pytest.raises(LeaseWaitExpiredError, match=r"'test-bound' stayed taken for 0\.05s"):
            async with bus.exclusive("test-bound"):
                pass


@in_virtual_time
async def test_a_change_whose_try_gets_no_answer_is_refused_at_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    class SilentRedis:
        async def eval(self, *_args: object) -> None:
            await asyncio.Event().wait()

    monkeypatch.setattr(redis_lease, "client_ctx", client_ctx_yielding(SilentRedis()))
    settings = BusSettings(redis=BusRedisSettings(redis_url="redis://localhost:1/0"), lock_wait_seconds=5)
    bus = WorkerBus(settings, kind=WorkerKind.serve, exit_drain=lambda: None)

    with pytest.raises(LeaseWaitExpiredError, match=r"'test-silent'.* was not taken within 5"):
        async with asyncio.timeout(500), bus.exclusive("test-silent"):
            pass


async def test_a_waiter_cancelled_mid_wait_does_not_strand_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = LockSeeingItsWaiters()
    monkeypatch.setitem(exclusive._process_locks, "test-cancel", lock)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with process_exclusive("test-cancel", wait_seconds=5):
            entered.set()
            await park_until(release)

    async def waiter() -> None:
        async with process_exclusive("test-cancel", wait_seconds=5):
            pass

    holding = asyncio.create_task(holder())
    await wait_reached(entered, "the holder's take")
    waiting = asyncio.create_task(waiter())
    await poll_until(lambda: bool(lock.waiting))
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    release.set()
    await holding

    async with process_exclusive("test-cancel", wait_seconds=WAIT_TIMEOUT_S):
        pass


def test_a_lock_refresh_not_below_the_lease_is_refused() -> None:
    with pytest.raises(ValueError, match=r"TAI_BUS_LOCK_REFRESH_SECONDS \(30.0\) must be below"):
        BusSettings(lock_lease_seconds=30, lock_refresh_seconds=30)
