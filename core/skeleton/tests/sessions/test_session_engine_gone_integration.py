"""The kind's report of its engine's end under the holder, between turns, on a REAL Postgres and Redis: the member's
refusals and the reports that change nothing, the loss and the session's one ``error`` in one write, and the one rule
that brings the engine up again or down after it.
"""

from __future__ import annotations

import asyncio

import pytest
from tai42_contract.agent_kinds import HoldEnded, RewindResult, RuntimeRefused, SessionRuntime, ShutdownResult
from tai42_kit.time_testing import poll_until

from tai42_skeleton.operations.sessions import rewind_session
from tai42_skeleton.sessions.actor.held import HoldEndedError
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.store import read_record

from .conftest import (
    SessionWorld,
    before_the_release,
    commands_taken_and_done,
    holder_lost,
    listener_fails,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

#: The refusal of a report made while the kind's ``start`` runs.
DURING_START = "engine_gone during start: an engine that ends before start returns is the start's failure"


async def _errors(world: SessionWorld, session_id: str) -> list[LoggedEvent]:
    return await world.events_named(session_id, "error")


async def _engine_gone_errors(world: SessionWorld, session_id: str) -> list[dict[str, object]]:
    return [event.data for event in await _errors(world, session_id) if event.data["code"] == "engine_gone"]


def _last(calls: list[str], call: str) -> int:
    return len(calls) - 1 - calls[::-1].index(call)


async def _starts(world: SessionWorld, count: int) -> None:
    async def started() -> bool:
        return world.kind.calls.count("start") >= count

    await poll_until(started)


async def _a_turn_that_left_work_open(world: SessionWorld, **body: object) -> str:
    """A session opened with ``body`` whose first turn left the work ``w1`` open, its record back to ``idle``."""
    session_id = await world.opened(**body)
    world.kind.start_work = "w1"
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    return session_id


async def test_a_report_through_an_ended_hold_is_refused_and_writes_nothing(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    await world.released(session_id)
    before = await world.event_names(session_id)
    with pytest.raises(HoldEnded) as refused:
        await world.runtime.engine_gone("process exited")
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert await world.event_names(session_id) == before


async def test_a_report_during_start_is_refused_with_the_start_s_text_and_writes_nothing(world: SessionWorld) -> None:
    refused: list[str] = []
    start = world.kind.start

    async def reporting_start(rt: SessionRuntime) -> None:
        try:
            await rt.engine_gone("process exited")
        except RuntimeRefused as exc:
            refused.append(str(exc))
        await start(rt)

    world.kind.start = reporting_start  # type: ignore[method-assign]
    session_id = await world.opened(keep_running=True)
    assert refused == [DURING_START]
    assert await _errors(world, session_id) == []
    assert await world.state(session_id) == "idle"


def _reporting_once_the_first_start_returned(world: SessionWorld) -> tuple[list[asyncio.Task[None]], list[str]]:
    """Have a task of the kind's report its engine's end once its next ``start`` returned: the report's task and the
    refusals of it."""
    refused: list[str] = []
    reports: list[asyncio.Task[None]] = []
    start = world.kind.start

    async def report(rt: SessionRuntime) -> None:
        try:
            await rt.engine_gone("process exited")
        except (HoldEnded, RuntimeRefused) as exc:
            refused.append(str(exc))

    async def start_then_report(rt: SessionRuntime) -> None:
        await start(rt)
        if not reports:
            reports.append(asyncio.create_task(report(rt)))

    world.kind.start = start_then_report  # type: ignore[method-assign]
    return reports, refused


async def test_a_report_once_start_returned_is_the_engine_s_end_and_the_engine_is_started_again(
    world: SessionWorld,
) -> None:
    reports, refused = _reporting_once_the_first_start_returned(world)
    session_id = await world.opened(keep_running=True)
    await asyncio.gather(*reports)
    await _starts(world, 2)
    assert refused == []
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]
    assert await world.state(session_id) == "idle"


async def test_a_second_report_of_one_end_changes_nothing(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.runtime
    await runtime.engine_gone("process exited")
    await runtime.engine_gone("transport refused")
    await _starts(world, 2)
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]


async def test_a_report_during_the_holder_s_shutdown_changes_nothing(world: SessionWorld) -> None:
    async def reporting_shutdown(rt: SessionRuntime) -> ShutdownResult:
        world.kind.calls.append("shutdown")
        await rt.engine_gone("process exited")
        world.kind.calls.append("reported")
        return ShutdownResult()

    world.kind.shutdown = reporting_shutdown  # type: ignore[method-assign]
    session_id = await world.opened_with_a_turn()
    await world.released(session_id)
    assert await _errors(world, session_id) == []
    assert world.kind.calls.count("shutdown") == 1
    assert "reported" in world.kind.calls
    assert await world.state(session_id) == "idle"


async def test_a_report_after_the_holder_s_shutdown_changes_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def report(_: str) -> None:
        await world.runtime.engine_gone("process exited")
        world.kind.calls.append("reported")

    before_the_release(monkeypatch, report)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    assert await _errors(world, session_id) == []
    assert world.kind.calls.count("shutdown") == 1
    assert world.kind.calls.count("start") == 1
    assert "reported" in world.kind.calls


async def test_a_report_after_the_compute_ended_with_the_session_failed_changes_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def report(_: str) -> None:
        await world.runtime.engine_gone("process exited")
        world.kind.calls.append("reported")

    before_the_release(monkeypatch, report)
    session_id = await world.opened(keep_running=True)
    await listener_fails(world)
    await world.until_event(session_id, "session.failed")
    await world.released(session_id)
    assert await _errors(world, session_id) == []
    assert await world.state(session_id) == "failed"
    assert world.kind.calls.count("start") == 1
    assert "reported" in world.kind.calls


async def test_a_report_between_turns_loses_the_open_work_and_writes_the_kind_s_error_in_one_write(
    world: SessionWorld,
) -> None:
    session_id = await _a_turn_that_left_work_open(world, keep_running=True)
    await world.runtime.engine_gone("process exited")
    events = await world.events(session_id)
    lost, error = events[-2:]
    assert (lost.event, lost.turn, lost.work_id, lost.data) == (
        "background.lost",
        1,
        "w1",
        {"work_id": "w1", "cause": "engine gone"},
    )
    assert (error.event, error.turn, error.work_id, error.data) == (
        "error",
        0,
        None,
        {"code": "engine_gone", "message": "process exited"},
    )
    assert await world.state(session_id) == "idle"


async def test_a_report_between_turns_with_no_work_open_still_writes_the_kind_s_error(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    await world.runtime.engine_gone("transport refused")
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "transport refused"}]
    assert await world.events_named(session_id, "background.lost") == []
    assert await world.state(session_id) == "idle"


async def test_a_report_on_a_keep_running_session_starts_the_engine_again_at_once(world: SessionWorld) -> None:
    session_id = await _a_turn_that_left_work_open(world, keep_running=True)
    starts = world.kind.calls.count("start")
    await world.runtime.engine_gone("process exited")
    await _starts(world, starts + 1)
    assert "shutdown" not in world.kind.calls
    holder = held_here(session_id)
    assert holder is not None

    async def engine_up() -> bool:
        return holder.held.engine_up

    await poll_until(engine_up)


async def test_a_report_without_keep_running_calls_the_shutdown_once_nothing_left_up(world: SessionWorld) -> None:
    session_id = await _a_turn_that_left_work_open(world)
    assert "shutdown" not in world.kind.calls
    await world.runtime.engine_gone("process exited")
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == 1
    assert world.kind.calls.count("start") == 1
    assert await world.state(session_id) == "idle"


async def test_the_shutdown_after_a_report_is_read_by_the_one_rule(world: SessionWorld) -> None:
    session_id = await _a_turn_that_left_work_open(world)
    world.kind.shutdown_failure = "the engine's state was not saved"
    await world.runtime.engine_gone("process exited")
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == {"code": "shutdown_failed", "message": "the engine's state was not saved"}
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]


def _rewind_reporting_the_engine_s_end(world: SessionWorld) -> str:
    """Have the kind's ``rewind`` report its engine's end and then refuse; the refusal's text."""
    refusal = "the engine ended inside the rewind; a rewind to turn 1 finishes it"

    async def rewind(rt: SessionRuntime, turn: int) -> RewindResult:
        world.kind.calls.append(f"rewind {turn}")
        await rt.engine_gone("process exited")
        raise RuntimeError(refusal)

    world.kind.rewind = rewind  # type: ignore[method-assign]
    return refusal


async def _rewound_with_a_report(world: SessionWorld, session_id: str) -> str:
    refusal = _rewind_reporting_the_engine_s_end(world)
    await rewind_session(session_id, turn=1)
    await world.until_event(session_id, "error", count=2)
    errors = [event.data for event in await _errors(world, session_id)]
    assert errors == [
        {"code": "engine_gone", "message": "process exited"},
        {"code": "rewind_refused", "message": refusal},
    ]
    assert "session.rewound" not in await world.event_names(session_id)
    assert await commands_taken_and_done(session_id, "rewind") == [(True, True)]
    return refusal


async def test_a_rewind_whose_engine_ends_inside_it_is_refused_and_the_engine_started_again(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    starts = world.kind.calls.count("start")
    await _rewound_with_a_report(world, session_id)
    await _starts(world, starts + 1)
    assert world.kind.calls.index("rewind 1") < _last(world.kind.calls, "start")
    assert await world.state(session_id) == "idle"


async def test_a_rewind_whose_engine_ends_inside_it_is_refused_and_the_engine_shut_down(world: SessionWorld) -> None:
    session_id = await world.opened_with_a_turn()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await _rewound_with_a_report(world, session_id)
    await world.released(session_id)
    calls = world.kind.calls
    assert calls.count("shutdown") == shutdowns + 1
    assert calls.index("rewind 1") < _last(calls, "shutdown")
    assert await world.state(session_id) == "idle"


async def _rewound_with_a_report_as_its_start_returned(world: SessionWorld, session_id: str) -> None:
    reports, refused = _reporting_once_the_first_start_returned(world)
    await rewind_session(session_id, turn=1)
    await world.until_event(session_id, "error")
    await asyncio.gather(*reports)
    assert refused == []
    await until_commands_done(world, session_id, "rewind")
    assert "rewind 1" not in world.kind.calls
    assert [event.data for event in await _errors(world, session_id)] == [
        {"code": "engine_gone", "message": "process exited"},
        {"code": "rewind_refused", "message": "engine ended before the rewind"},
    ]
    assert "session.rewound" not in await world.event_names(session_id)
    assert await commands_taken_and_done(session_id, "rewind") == [(True, True)]


async def test_a_rewind_whose_engine_ends_as_its_start_returns_is_not_applied_and_the_engine_shut_down(
    world: SessionWorld,
) -> None:
    session_id = await world.opened_with_a_turn()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    await _rewound_with_a_report_as_its_start_returned(world, session_id)
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == shutdowns + 1
    assert "rewind 1" not in world.kind.calls
    assert await world.state(session_id) == "idle"


async def test_a_rewind_whose_engine_ends_as_its_start_returns_is_not_applied_and_the_engine_started_again(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    await holder_lost(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert record.sandbox_session_id is not None
    await world.sandbox.sleep_session(record.sandbox_session_id)
    await taken_by_the_next_holder(session_id)
    await world.released(session_id)
    starts = world.kind.calls.count("start")
    await _rewound_with_a_report_as_its_start_returned(world, session_id)
    await _starts(world, starts + 2)
    assert "rewind 1" not in world.kind.calls
    assert await world.state(session_id) == "idle"


def _rewind_returning_after_a_report(world: SessionWorld, *, beside: bool) -> list[asyncio.Task[None]]:
    """Have the kind's ``rewind`` report its engine's end, from a task beside it or inside it, and then return."""
    reports: list[asyncio.Task[None]] = []

    async def rewind(rt: SessionRuntime, turn: int) -> RewindResult:
        world.kind.calls.append(f"rewind {turn}")
        if beside:
            reports.append(asyncio.create_task(rt.engine_gone("process exited")))
            await asyncio.sleep(0)
        else:
            await rt.engine_gone("process exited")
        return RewindResult(files_restored=True)

    world.kind.rewind = rewind  # type: ignore[method-assign]
    return reports


@pytest.mark.parametrize("beside", [True, False], ids=["beside", "inside"])
async def test_a_rewind_returning_after_a_report_of_its_engine_s_end_is_applied_and_the_engine_started_again(
    world: SessionWorld, beside: bool
) -> None:
    session_id = await world.opened(keep_running=True)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.idle(session_id)
    starts = world.kind.calls.count("start")
    reports = _rewind_returning_after_a_report(world, beside=beside)
    await rewind_session(session_id, turn=1)
    await until_commands_done(world, session_id, "rewind")
    await asyncio.gather(*reports)
    assert await _engine_gone_errors(world, session_id) == [{"code": "engine_gone", "message": "process exited"}]
    assert [event.data["code"] for event in await _errors(world, session_id)] == ["engine_gone"]
    (rewound,) = await world.events_named(session_id, "session.rewound")
    assert rewound.data == {"turn": 1, "files_restored": True}
    names = await world.event_names(session_id)
    assert _last(names, "error") < names.index("session.rewound")
    assert await commands_taken_and_done(session_id, "rewind") == [(True, True)]
    await _starts(world, starts + 1)
    assert world.kind.calls.index("rewind 1") < _last(world.kind.calls, "start")
    assert await world.state(session_id) == "idle"
