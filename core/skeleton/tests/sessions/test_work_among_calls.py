"""A turn's own work run among its hold's calls: its value, its end by a stop or the hold's end, its failure."""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import bridge
from tai42_skeleton.sessions.actor.bridge import (
    CONVERSION_CALL,
    InFlightCall,
    end_calls_of_turn,
    end_calls_with_the_hold,
    run_among_calls,
)
from tai42_skeleton.sessions.actor.kind_events import refuse_unrecordable


async def test_a_work_s_value_is_the_caller_s_and_it_is_held_while_it_runs() -> None:
    in_flight: dict[str, InFlightCall] = {}

    async def work() -> str:
        assert in_flight["w"].turn == 1
        return "done"

    assert await run_among_calls(in_flight, "w", 1, work) == "done"
    assert in_flight == {}


@pytest.mark.parametrize("by_the_hold", [False, True], ids=["stop", "hold's end"])
async def test_an_end_cancels_the_work_and_its_task_raises_nothing(by_the_hold: bool) -> None:
    in_flight: dict[str, InFlightCall] = {}
    begun, cancelled = asyncio.Event(), asyncio.Event()

    async def work() -> str:
        begun.set()
        try:
            await park_until(asyncio.Event())
        finally:
            cancelled.set()
        return "never"

    running = asyncio.create_task(run_among_calls(in_flight, "w", 1, work))
    await wait_reached(begun, "the work")
    assert end_calls_of_turn(in_flight, 2) == []
    tasks = end_calls_with_the_hold(in_flight) if by_the_hold else end_calls_of_turn(in_flight, 1)
    assert await asyncio.gather(*tasks) == [None]
    assert await running is None
    assert cancelled.is_set()
    assert in_flight == {}


async def test_a_work_ended_before_it_began_never_begins() -> None:
    in_flight: dict[str, InFlightCall] = {}
    ran: list[None] = []

    async def work() -> str:
        ran.append(None)
        return "done"

    running = asyncio.create_task(run_among_calls(in_flight, "w", 1, work))
    asyncio.get_running_loop().call_soon(end_calls_of_turn, in_flight, 1)
    assert await running is None
    assert ran == []


async def test_a_work_s_failure_is_raised_to_its_caller() -> None:
    in_flight: dict[str, InFlightCall] = {}

    async def work() -> str:
        raise ConnectionError("the store went away")

    with pytest.raises(ConnectionError, match="the store went away"):
        await run_among_calls(in_flight, "w", 1, work)
    assert in_flight == {}


async def test_a_failure_met_while_the_work_ends_is_logged_and_the_end_stands(
    caplog: pytest.LogCaptureFixture,
) -> None:
    in_flight: dict[str, InFlightCall] = {}
    begun = asyncio.Event()

    async def work() -> str:
        begun.set()
        try:
            await park_until(asyncio.Event())
        except asyncio.CancelledError:
            raise ConnectionError("the run's end was not written") from None
        return "never"

    running = asyncio.create_task(run_among_calls(in_flight, "w", 1, work))
    await wait_reached(begun, "the work")
    with caplog.at_level(logging.WARNING, logger=bridge.__name__):
        assert await asyncio.gather(*end_calls_of_turn(in_flight, 1)) == [None]
    assert await running is None
    (logged,) = [record for record in caplog.records if record.name == bridge.__name__]
    assert logged.getMessage() == "sessions: a work of turn 1 failed while it was ended"


def test_no_engine_s_call_can_have_the_conversion_s_id() -> None:
    with pytest.raises(ActRefusedError):
        refuse_unrecordable("the call's id", CONVERSION_CALL)
