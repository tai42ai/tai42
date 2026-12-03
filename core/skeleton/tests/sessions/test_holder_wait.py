"""A wait on the task holding a session: a fork-opened session's holder is held by its source's task until it runs in
its own, and a call waiting on it follows that task, answered or told the holder ended first."""

from __future__ import annotations

import asyncio

import pytest

from tai42_skeleton.sessions.actor.held import Hold
from tai42_skeleton.sessions.actor.holder import Holder

from .conftest import held_session


def _holding_until(monkeypatch: pytest.MonkeyPatch, holder: Holder, ends: asyncio.Event) -> Holder:
    """``holder`` whose hold runs no store work: it renews and listens on nothing and drains until ``ends`` is set."""

    async def forever() -> None:
        await asyncio.Event().wait()

    async def drain() -> None:
        await ends.wait()

    monkeypatch.setattr(holder, "_renew", forever)
    monkeypatch.setattr(holder, "_listen", forever)
    monkeypatch.setattr(holder, "_drain", drain)
    return holder


async def _a_fork_opened_holder_waited_on(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[asyncio.Event, asyncio.Task[None], Holder, asyncio.Future[int], asyncio.Task[bool]]:
    """A source holder running, the holder of the session its fork opens made in its task, and a call waiting on that
    holder: the event that ends the source's hold, its task, the fork-opened holder, the call's answer and its wait."""
    source_ends = asyncio.Event()
    source = _holding_until(
        monkeypatch, Holder(held_session(Hold("token-s-source"), session_id="s-source"), continued=True), source_ends
    )
    source_task = asyncio.create_task(source.run())
    await asyncio.sleep(0)
    forked = source.continue_hold(held_session(Hold("token-s-forked"), session_id="s-forked"))
    answer: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    waiting = asyncio.create_task(forked.until_done_or_lost(answer))
    await asyncio.sleep(0)
    return source_ends, source_task, forked, answer, waiting


async def test_a_call_waiting_on_a_fork_opened_holder_whose_source_ends_before_it_is_served_is_told_it_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_ends, source_task, _, answer, waiting = await _a_fork_opened_holder_waited_on(monkeypatch)
    source_ends.set()
    assert await asyncio.wait_for(waiting, 5) is False
    assert source_task.done()
    assert not answer.done()


async def test_a_call_waiting_on_a_fork_opened_holder_follows_it_into_its_own_task_and_is_told_when_that_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_ends, source_task, forked, answer, waiting = await _a_fork_opened_holder_waited_on(monkeypatch)
    forked_ends = asyncio.Event()
    forked_task = asyncio.create_task(_holding_until(monkeypatch, forked, forked_ends).run())
    await asyncio.sleep(0)
    source_ends.set()
    await source_task
    await asyncio.sleep(0.05)
    assert not waiting.done()
    forked_ends.set()
    assert await asyncio.wait_for(waiting, 5) is False
    assert forked_task.done()
    assert not answer.done()


async def test_a_call_waiting_on_a_fork_opened_holder_answered_while_it_follows_the_source_returns_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_ends, source_task, _, answer, waiting = await _a_fork_opened_holder_waited_on(monkeypatch)
    answer.set_result(3)
    assert await asyncio.wait_for(waiting, 5) is True
    assert not source_task.done()
    source_ends.set()
    await source_task
