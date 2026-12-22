"""A job waiting through ``hold_recorded`` or ``hold_recorded_blocking`` parks its fork-gate span.

The holder of the lock or span it waits on may be starting a module re-import, which must not
wait for a job that cannot move until the holder lets go. The span counts again before the job
holds what it waited for, and a job stopped while its span counts again is left holding nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
from tai42_kit.fork_gate import SPAN_WAIT_THREAD, fork_gate
from tai42_kit.process_lock import ProcessLock
from tai42_kit.process_testing import a_thread_named
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.app.reload_gate import GateParty, hold_recorded, hold_recorded_blocking

from .._fakes.fork_gate_exclusive import ExclusiveForkGateHolder
from .fake_pipeline import FakeConfigStore


@contextmanager
def _span_held_elsewhere(store: FakeConfigStore) -> Iterator[Callable[[], None]]:
    """Hold ``store``'s span as another process would; yields the call that lets it go.

    Let go on exit too, so a failing test never leaves a thread blocked entering the span.
    """
    store.span_lock.acquire()
    held = [True]

    def let_go() -> None:
        held[0] = False
        store.span_lock.release()

    try:
        yield let_go
    finally:
        if held[0]:
            store.span_lock.release()


class _Nobody(GateParty):
    """A waiting party that is no admitted work and no task; ``waiting`` is set once it waits."""

    def __init__(self) -> None:
        super().__init__(admission=None, task=None, task_epoch=None)
        self.waiting = asyncio.Event()

    def wait(self) -> None:
        super().wait()
        self.waiting.set()


class _HeldElsewhere:
    """A lock held by work that is no job, from :meth:`take` until :meth:`let_go`."""

    def __init__(self, lock: ProcessLock) -> None:
        self._lock = lock
        self._let_go = asyncio.Event()
        self._holder: asyncio.Task[None] | None = None

    async def _hold(self) -> None:
        async with self._lock.held():
            await park_until(self._let_go)

    async def take(self) -> None:
        self._holder = asyncio.create_task(self._hold())
        await poll_until(lambda: self._lock.locked)

    async def let_go(self) -> None:
        """Release the lock; returns once the release is observed."""
        assert self._holder is not None
        self._let_go.set()
        await asyncio.wait_for(self._holder, WAIT_TIMEOUT_S)


async def test_a_job_waiting_for_a_recorded_lock_does_not_count_until_it_holds_it() -> None:
    lock = ProcessLock()
    elsewhere = _HeldElsewhere(lock)
    await elsewhere.take()
    inside: list[int] = []
    party = _Nobody()

    async def job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S), hold_recorded(lock.held(), party):
            inside.append(fork_gate.live_spans)

    task = asyncio.create_task(job())
    await asyncio.wait_for(party.waiting.wait(), WAIT_TIMEOUT_S)
    assert fork_gate.live_spans == 0
    await elsewhere.let_go()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert inside == [1]


async def test_a_job_cancelled_while_its_span_counts_again_does_not_keep_the_recorded_lock(
    exclusive_fork_gate: ExclusiveForkGateHolder,
) -> None:
    lock = ProcessLock()
    elsewhere = _HeldElsewhere(lock)
    await elsewhere.take()
    ran: list[bool] = []
    party = _Nobody()

    async def job() -> None:
        async with fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S), hold_recorded(lock.held(), party):
            ran.append(True)

    task = asyncio.create_task(job())
    await asyncio.wait_for(party.waiting.wait(), WAIT_TIMEOUT_S)
    assert fork_gate.live_spans == 0
    await exclusive_fork_gate.hold()
    await elsewhere.let_go()
    await poll_until(lambda: lock.locked)
    task.cancel()
    await poll_until(lambda: a_thread_named(SPAN_WAIT_THREAD))
    assert not task.done()
    exclusive_fork_gate.release()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert ran == []
    assert not lock.locked
    assert fork_gate.live_spans == 0


async def test_a_job_blocked_entering_a_recorded_span_does_not_count_until_it_is_inside() -> None:
    store = FakeConfigStore()
    inside: list[int] = []
    party = _Nobody()

    async def job() -> None:
        async with (
            fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S),
            hold_recorded_blocking(store.exclusive_write(), party),
        ):
            inside.append(fork_gate.live_spans)

    with _span_held_elsewhere(store) as let_go:
        task = asyncio.create_task(job())
        await asyncio.wait_for(party.waiting.wait(), WAIT_TIMEOUT_S)
        assert fork_gate.live_spans == 0
        let_go()
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert inside == [1]
    assert store.events == ["exclusive_write:enter", "exclusive_write:exit"]


async def test_a_job_cancelled_while_its_span_counts_again_leaves_the_recorded_span(
    exclusive_fork_gate: ExclusiveForkGateHolder,
) -> None:
    store = FakeConfigStore()
    ran: list[bool] = []
    party = _Nobody()

    async def job() -> None:
        async with (
            fork_gate.job_span_async(timeout=WAIT_TIMEOUT_S),
            hold_recorded_blocking(store.exclusive_write(), party),
        ):
            ran.append(True)

    with _span_held_elsewhere(store) as let_go:
        task = asyncio.create_task(job())
        await asyncio.wait_for(party.waiting.wait(), WAIT_TIMEOUT_S)
        assert fork_gate.live_spans == 0
        await exclusive_fork_gate.hold()
        let_go()
        await poll_until(lambda: store.events == ["exclusive_write:enter"])
        task.cancel()
        await poll_until(lambda: a_thread_named(SPAN_WAIT_THREAD))
        assert not task.done()
        exclusive_fork_gate.release()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert ran == []
    assert store.events == ["exclusive_write:enter", "exclusive_write:exit"]
    assert not store.span_lock.locked()
    assert fork_gate.live_spans == 0
