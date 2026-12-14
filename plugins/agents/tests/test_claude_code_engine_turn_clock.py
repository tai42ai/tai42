"""The turn's clock: what it counts, what it does not, and how it ends."""

from __future__ import annotations

import asyncio

from tai42_agents.claude_code.engine.turn_clock import TurnClock

from ._asynchronous import asynchronous, let_pass

SECONDS = 60


def _running_out(clock: TurnClock) -> asyncio.Task[bool]:
    return asyncio.create_task(clock.runs_out())


async def _is_running(ending: asyncio.Task[bool]) -> bool:
    for _ in range(5):
        await asyncio.sleep(0)
    return not ending.done()


@asynchronous
async def test_the_seconds_run_out_and_not_before() -> None:
    ending = _running_out(TurnClock(SECONDS))
    let_pass(SECONDS - 10)
    assert await _is_running(ending)
    let_pass(10)
    assert await ending is True


@asynchronous
async def test_a_closed_clock_never_runs_out() -> None:
    clock = TurnClock(SECONDS)
    clock.close()
    let_pass(SECONDS)
    assert await clock.runs_out() is False


@asynchronous
async def test_nothing_is_counted_until_the_last_wait_ends() -> None:
    clock = TurnClock(SECONDS)
    ending = _running_out(clock)
    clock.stop_for("question")
    clock.stop_for("call")
    let_pass(SECONDS)
    clock.go_on_after("question")
    let_pass(SECONDS)
    assert await _is_running(ending)
    clock.go_on_after("call")
    assert await _is_running(ending)
    let_pass(SECONDS)
    assert await ending is True


@asynchronous
async def test_the_seconds_before_a_wait_stay_counted() -> None:
    clock = TurnClock(SECONDS)
    ending = _running_out(clock)
    let_pass(SECONDS - 20)
    clock.stop_for("call")
    clock.go_on_after("call")
    assert await _is_running(ending)
    let_pass(20)
    assert await ending is True


@asynchronous
async def test_a_wait_it_does_not_know_changes_nothing() -> None:
    clock = TurnClock(SECONDS)
    clock.go_on_after("call")
    let_pass(SECONDS)
    assert await clock.runs_out() is True


@asynchronous
async def test_a_wait_that_ends_after_the_close_starts_nothing() -> None:
    clock = TurnClock(SECONDS)
    clock.stop_for("call")
    clock.close()
    clock.go_on_after("call")
    let_pass(SECONDS)
    assert await clock.runs_out() is False
