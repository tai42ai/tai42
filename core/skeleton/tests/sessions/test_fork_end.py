"""A fork's end hands its session to a holder of its own only once the writes in flight under the shared hold ended."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from tai42_skeleton.sessions.actor import forking as forking_module
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.held import HeldSession, Hold, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.queue import Command

from .conftest import held_session


async def test_a_fork_s_end_serves_its_session_once_the_view_s_write_in_flight_under_the_shared_hold_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    source = Holder(held_session(Hold("t-1"), session_id="src"))

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[object]:
        order.append(f"enter {fence_ids}")
        yield object()
        await asyncio.sleep(0)
        order.append(f"exit {fence_ids}")

    async def take_forked(holder: Holder, forked_id: str) -> HeldSession:
        return held_session(holder.held.hold, session_id=forked_id, held_under=holder.held.session_id)

    writing: list[asyncio.Task[None]] = []

    async def run_fork(source: Holder, forked: Holder, command: Command, turn: int | None) -> None:
        # A write of the view begun under the shared hold, still in flight as the fork ends.
        async def kind_write() -> None:
            async with forked.held.fenced():
                await asyncio.sleep(0)

        writing.append(asyncio.create_task(kind_write()))
        await asyncio.sleep(0)

    def serve(holder: Holder) -> None:
        order.append(f"served {holder.held.session_id} on its own hold: {holder.held.hold is not source.held.hold}")

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    monkeypatch.setattr(forking_module, "_take_forked", take_forked)
    monkeypatch.setattr(forking_module, "_run_fork", run_fork)
    monkeypatch.setattr(forking_module, "serve", serve)
    command = Command(1, "src", "fork", {"session": "frk"}, datetime.now(UTC), None, None)

    await forking_module.execute_fork(source, command)
    await asyncio.gather(*writing)
    assert order == ["enter ('src', 'frk')", "exit ('src', 'frk')", "served frk on its own hold: True"]


async def test_a_fork_whose_source_s_hold_ended_after_its_last_write_leaves_its_view_on_that_ended_hold_unserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = Holder(held_session(Hold("t-1"), session_id="src"))
    forks: list[Holder] = []
    served: list[Holder] = []

    async def take_forked(holder: Holder, forked_id: str) -> HeldSession:
        return held_session(holder.held.hold, session_id=forked_id, held_under=holder.held.session_id)

    async def run_fork(source: Holder, forked: Holder, command: Command, turn: int | None) -> None:
        forks.append(forked)
        source.held.end_hold_on(RuntimeError("the source's renewal failed"))

    monkeypatch.setattr(forking_module, "_take_forked", take_forked)
    monkeypatch.setattr(forking_module, "_run_fork", run_fork)
    monkeypatch.setattr(forking_module, "serve", served.append)
    command = Command(1, "src", "fork", {"session": "frk"}, datetime.now(UTC), None, None)

    with pytest.raises(HoldEndedError, match=r"^the hold on session frk has ended$"):
        await forking_module.execute_fork(source, command)
    assert served == []
    assert forks[0].held.hold is source.held.hold
    assert forks[0].runtime.hold_ended is True
