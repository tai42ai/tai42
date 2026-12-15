"""The kind reads its hold's end through the runtime: ``hold_ended`` false through the hold and true from its end, set
before the turn's task is cancelled, and ``wait_hold_end`` returning at that end, at once where it has come.

A fork-opened view's runtime reads its source's hold until the view takes a hold of its own, then that hold alone."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import SessionRuntime
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, wait_reached

from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.held import Hold, HoldEndedError, WorkerStoppedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import held_session


class _HoldWorld:
    """A holder that runs no store work, its renewal, listener and drain each a stand-in the test drives.

    Its running turn's task parks until cancelled and records what the runtime read of the hold at that cancel.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.holder = Holder(held_session(Hold("t-1")), continued=True)
        self.lose_lease = asyncio.Event()
        self.fail_listener = asyncio.Event()
        self.drain_ends = asyncio.Event()
        self.seen_at_the_turn_s_cancel: list[bool] = []
        self.drain: Callable[[], Awaitable[None]] = self._parked_drain

        async def renew() -> None:
            await park_until(self.lose_lease)
            raise LeaseLostError("s-1")

        async def listen() -> None:
            await park_until(self.fail_listener)
            raise RuntimeError("the listener went down")

        async def drain() -> None:
            await self.drain()

        async def lease_kept() -> bool:
            return False

        monkeypatch.setattr(self.holder, "_renew", renew)
        monkeypatch.setattr(self.holder, "_listen", listen)
        monkeypatch.setattr(self.holder, "_drain", drain)
        monkeypatch.setattr(self.holder.held, "lease_is_lost", lease_kept)

    @property
    def runtime(self) -> SessionRuntime:
        return self.holder.runtime

    async def _parked_drain(self) -> None:
        await park_until(self.drain_ends)

    async def _turn(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.seen_at_the_turn_s_cancel.append(self.runtime.hold_ended)
            raise

    async def running(self) -> tuple[asyncio.Task[None], asyncio.Task[None]]:
        """The holder's run with a turn running, and a wait on the hold's end begun through the hold."""
        self.holder.held.turn = cast(Any, SimpleNamespace(task=asyncio.create_task(self._turn())))
        task = asyncio.create_task(self.holder.run())
        waiter = asyncio.create_task(self.runtime.wait_hold_end())
        await asyncio.sleep(0)
        assert self.runtime.hold_ended is False
        assert not waiter.done()
        return task, waiter

    async def assert_ended(self, waiter: asyncio.Task[None]) -> None:
        """The wait returned, the fact reads the end, and a wait begun after it returns at once."""
        await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
        assert self.runtime.hold_ended is True
        again = asyncio.create_task(self.runtime.wait_hold_end())
        await asyncio.sleep(0)
        assert again.done()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _HoldWorld:
    return _HoldWorld(monkeypatch)


async def test_a_release_ends_the_hold_at_its_lease_ending_write(
    world: _HoldWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def committed(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        yield SimpleNamespace()

    async def lease_ended(write: Any) -> bool:
        return True

    release = asyncio.Event()
    released = asyncio.Event()

    async def releasing_drain() -> None:
        await park_until(release)
        await world.holder.run_lease_ending_write(lease_ended)
        released.set()
        await park_until(world.drain_ends)

    monkeypatch.setattr(held_module, "fenced_write", committed)
    world.drain = releasing_drain
    task, waiter = await world.running()
    release.set()
    await wait_reached(released, "the lease-ending write")
    await world.assert_ended(waiter)
    world.drain_ends.set()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert world.seen_at_the_turn_s_cancel == [True]


async def test_a_failure_ends_the_hold(world: _HoldWorld) -> None:
    task, waiter = await world.running()
    world.fail_listener.set()
    await world.assert_ended(waiter)
    world.drain_ends.set()
    with pytest.raises(RuntimeError, match="the listener went down"):
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert world.seen_at_the_turn_s_cancel == [True]


async def test_a_lost_lease_ends_the_hold(world: _HoldWorld) -> None:
    task, waiter = await world.running()
    world.lose_lease.set()
    await world.assert_ended(waiter)
    world.drain_ends.set()
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert isinstance(world.holder.held.hold.failure, LeaseLostError)
    assert world.seen_at_the_turn_s_cancel == [True]


async def test_the_worker_s_stop_ends_the_hold(world: _HoldWorld) -> None:
    async def drain_reading_the_stop() -> None:
        await park_until(world.holder.held.hold.wake)
        world.holder.held.read_stop()

    world.drain = drain_reading_the_stop
    task, waiter = await world.running()
    world.holder.stop()
    await world.assert_ended(waiter)
    await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert isinstance(world.holder.held.hold.failure, WorkerStoppedError)
    assert world.seen_at_the_turn_s_cancel == [True]


async def test_a_cancel_ends_the_hold(world: _HoldWorld) -> None:
    task, waiter = await world.running()
    task.cancel()
    await world.assert_ended(waiter)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, WAIT_TIMEOUT_S)
    assert world.seen_at_the_turn_s_cancel == [True]


async def test_a_fork_opened_view_reads_its_source_s_hold_while_it_shares_it() -> None:
    source = Hold("t-1")
    view = Holder(held_session(source, session_id="s-2", held_under="s-1"), continued=True)
    waiter = asyncio.create_task(view.runtime.wait_hold_end())
    await asyncio.sleep(0)
    assert view.runtime.hold_ended is False
    source.end()
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert view.runtime.hold_ended is True


async def test_a_fork_opened_view_s_wait_follows_it_to_a_hold_of_its_own_and_returns_at_that_hold_s_end() -> None:
    source = Hold("t-1")
    view = Holder(held_session(source, session_id="s-2", held_under="s-1"), continued=True)
    waiter = asyncio.create_task(view.runtime.wait_hold_end())
    await asyncio.sleep(0)
    await view.held.take_a_hold_of_its_own()
    await asyncio.sleep(0)
    assert view.runtime.hold_ended is False
    assert not waiter.done()
    view.held.end_hold_on(RuntimeError("the view's own hold failed"))
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    assert view.runtime.hold_ended is True
    assert source.ended is False


async def test_a_fork_opened_view_s_own_hold_is_not_ended_by_its_source_s_end() -> None:
    source = Hold("t-1")
    view = Holder(held_session(source, session_id="s-2", held_under="s-1"), continued=True)
    waiter = asyncio.create_task(view.runtime.wait_hold_end())
    await asyncio.sleep(0)
    await view.held.take_a_hold_of_its_own()
    source.end()
    await asyncio.sleep(0)
    assert view.runtime.hold_ended is False
    assert not waiter.done()
    waiter.cancel()


async def test_a_fork_opened_view_whose_shared_hold_ended_takes_no_hold_of_its_own() -> None:
    source = Hold("t-1")
    view = Holder(held_session(source, session_id="s-2", held_under="s-1"), continued=True)
    waiter = asyncio.create_task(view.runtime.wait_hold_end())
    source.end()
    await asyncio.wait_for(waiter, WAIT_TIMEOUT_S)
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-2 has ended$"):
        await view.held.take_a_hold_of_its_own()
    assert view.held.hold is source
    assert view.runtime.hold_ended is True
    with pytest.raises(HoldEndedError):
        view.held.require_hold()
