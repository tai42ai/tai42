"""The turn's clock: what it counts, what it does not, and how it ends."""

from __future__ import annotations

import asyncio

from tai42_agents.claude_code.engine.turn_clock import TurnClock

from ._asynchronous import asynchronous

SOON = 0.02
LATER = 0.06


async def _is_running_after(clock: TurnClock, seconds: float) -> bool:
    try:
        await asyncio.wait_for(clock.runs_out(), seconds)
    except TimeoutError:
        return True
    return False


@asynchronous
async def test_the_seconds_run_out() -> None:
    assert await TurnClock(SOON).runs_out() is True


@asynchronous
async def test_a_closed_clock_never_runs_out() -> None:
    clock = TurnClock(SOON)
    clock.close()
    await asyncio.sleep(LATER)
    assert await clock.runs_out() is False


@asynchronous
async def test_nothing_is_counted_until_the_last_wait_ends() -> None:
    clock = TurnClock(SOON)
    clock.stop_for("question")
    clock.stop_for("call")
    assert await _is_running_after(clock, LATER)
    clock.go_on_after("question")
    assert await _is_running_after(clock, LATER)
    clock.go_on_after("call")
    assert await clock.runs_out() is True


@asynchronous
async def test_the_seconds_before_a_wait_stay_counted() -> None:
    clock = TurnClock(0.2)
    await asyncio.sleep(0.15)
    clock.stop_for("call")
    clock.go_on_after("call")
    assert not await _is_running_after(clock, 0.15)


@asynchronous
async def test_a_wait_it_does_not_know_changes_nothing() -> None:
    clock = TurnClock(SOON)
    clock.go_on_after("call")
    assert await clock.runs_out() is True


@asynchronous
async def test_a_wait_that_ends_after_the_close_starts_nothing() -> None:
    clock = TurnClock(SOON)
    clock.stop_for("call")
    clock.close()
    clock.go_on_after("call")
    await asyncio.sleep(LATER)
    assert await clock.runs_out() is False
