"""A turn's row on a REAL Postgres and Redis: opened with its ``turn.started``, at both doors a turn starts through, and
its figures the turn's usage with its works' added, its error the failure the turn's log holds.

A holder lost while a turn opens leaves the log and the runs index agreeing: no ``turn.started`` without its row,
no row without its ``turn.started``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    BackgroundFinishedEvent,
    ErrorEvent,
    FinalMessage,
    HoldEnded,
    KindFailure,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    TurnUsage,
    UsageEvent,
    WorkFinished,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.operations.sessions import get_session, stop_session
from tai42_skeleton.runs.models import RunIndexFilter, RunRow, RunScope
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.utils.tasks import cancel_and_wait

from .conftest import (
    ENGINE_ORIGIN,
    SessionWorld,
    call_held_between,
    holder_lost,
    turn_row,
    wrap_the_run_index_store,
)

pytestmark = pytest.mark.integration


# The runs index's writes of a start row: pooled, and in the caller's transaction.
_START_ROW_WRITES = ("insert_start", "insert_start_in")


class _HeldStartRow:
    """The runs index with its first start-row write held, never released; every other call passes through."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.entered = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        operation = getattr(self._store, name)
        if name not in _START_ROW_WRITES:
            return operation

        async def held(*args: Any, **kwargs: Any) -> Any:
            if not self.entered.is_set():
                self.entered.set()
                await asyncio.Event().wait()
            return await operation(*args, **kwargs)

        return held


@pytest.fixture
def held_start_row(monkeypatch: pytest.MonkeyPatch) -> _HeldStartRow:
    return wrap_the_run_index_store(monkeypatch, turns, _HeldStartRow)


async def _lost_inside_the_start_row(world: SessionWorld, held: _HeldStartRow, session_id: str) -> None:
    """The holder lost while the turn's start row is being written; its lease lapsed."""

    async def entered() -> bool:
        return held.entered.is_set()

    await poll_until(entered)
    await holder_lost(session_id)


async def _turn_rows(session_id: str) -> list[RunRow]:
    page = await get_run_index_store().list(RunScope(every_row=True), RunIndexFilter(session=session_id), limit=100)
    return [entry.row for entry in page.rows]


async def _started_turns(world: SessionWorld, session_id: str) -> list[int]:
    return [event.turn for event in await world.events_named(session_id, "turn.started")]


async def test_a_holder_lost_while_an_input_s_turn_opens_leaves_no_turn_without_its_row(
    world: SessionWorld, held_start_row: _HeldStartRow
) -> None:
    session_id = await world.opened()
    sending: asyncio.Task[Any] = asyncio.create_task(world.send(session_id, "first"))
    await _lost_inside_the_start_row(world, held_start_row, session_id)
    await cancel_and_wait(sending)
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    assert await _started_turns(world, session_id) == [1]
    row = await turn_row(session_id, 1)
    assert (row.kind, row.session_id, row.turn, row.outcome) == ("turn", session_id, 1, "success")
    assert [row.turn for row in await _turn_rows(session_id)] == [1]
    assert (await get_session(session_id))["usage"]["turns"] == 1
    assert world.kind.calls.count("turn first") == 1


async def test_a_holder_lost_while_an_engine_turn_opens_leaves_no_turn_without_its_row(
    world: SessionWorld, held_start_row: _HeldStartRow
) -> None:
    session_id = await world.opened(keep_running=True)
    opening: asyncio.Task[Any] = asyncio.create_task(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"))
    await _lost_inside_the_start_row(world, held_start_row, session_id)
    with pytest.raises(HoldEnded, match=r"^engine turn fe1 was lost with its worker$"):
        await opening
    assert await hold_and_serve(session_id) is not None

    await world.until_event(session_id, "error")
    assert await _started_turns(world, session_id) == []
    assert await _turn_rows(session_id) == []
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "engine_turn_refused", "message": "engine turn fe1 was lost with its worker"}


_WORK_USAGE = UsageEvent(frame_id="fw-usage", data=TurnUsage(input_tokens=1, output_tokens=2, cost_usd=0.5))
_WORK_FINISHED = BackgroundFinishedEvent(frame_id="fw-end", data=WorkFinished(work_id="w1", ok=True, result="done"))


async def _figures(session_id: str) -> tuple[int | None, int | None, float | None]:
    row = await turn_row(session_id, 1)
    return row.input_tokens, row.output_tokens, row.cost_usd


async def test_a_work_s_usage_after_its_turn_ended_is_added_to_the_turn_s_row(world: SessionWorld) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    assert await _figures(session_id) == (3, 5, 0.25)

    await world.runtime.work("w1").emit(_WORK_USAGE)

    assert await _figures(session_id) == (4, 7, 0.75)
    usage = (await get_session(session_id))["usage"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["cost_usd"]) == (4, 7, 0.75)
    await world.runtime.work("w1").emit(_WORK_FINISHED)
    await world.released(session_id)


async def test_a_work_s_usage_before_its_turn_ended_is_kept_on_the_turn_s_row(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    ending, end_released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "write_turn_end", call_held_between(ending, end_released, turns.write_turn_end))
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await asyncio.wait_for(ending.wait(), WAIT_TIMEOUT_S)

    await world.runtime.work("w1").emit(_WORK_USAGE)
    end_released.set()

    await world.until_event(session_id, "turn.ended")
    assert await _figures(session_id) == (4, 7, 0.75)
    await world.runtime.work("w1").emit(_WORK_FINISHED)
    await world.released(session_id)


async def _raising(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
    yield ErrorEvent(data=KindFailure(code="tool_failed", message="a tool failed"))
    raise RuntimeError("the engine broke")


async def _emitting_a_refused_event(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
    yield MessageFinalEvent(data=FinalMessage(text="with no frame"))


@pytest.mark.parametrize("failing", [_raising, _emitting_a_refused_event])
async def test_a_failed_turn_s_row_carries_the_text_of_its_failure_s_error(
    world: SessionWorld, failing: Callable[..., AsyncIterator[Any]]
) -> None:
    world.kind.turn = failing  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    newest = (await world.events_named(session_id, "error"))[-1]
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("error", newest.data["message"])
    await world.released(session_id)


async def test_a_turn_that_wrote_an_error_and_did_not_fail_carries_none_on_its_row(world: SessionWorld) -> None:
    async def recovering(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield ErrorEvent(data=KindFailure(code="tool_failed", message="a tool failed"))

    world.kind.turn = recovering  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")

    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("success", None)
    await world.released(session_id)


async def test_a_stopped_turn_whose_kind_raised_carries_no_error_on_its_row(world: SessionWorld) -> None:
    running, interrupted = asyncio.Event(), asyncio.Event()

    async def raising_at_its_interrupt(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        running.set()
        await park_until(interrupted)
        raise RuntimeError("the engine was interrupted")
        yield  # pragma: no cover - makes this a generator

    async def interrupt(rt: SessionRuntime) -> None:
        interrupted.set()

    world.kind.turn = raising_at_its_interrupt  # type: ignore[method-assign]
    world.kind.interrupt = interrupt  # type: ignore[method-assign]
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await asyncio.wait_for(running.wait(), WAIT_TIMEOUT_S)
    await stop_session(session_id)
    await world.until_event(session_id, "turn.ended")

    (error,) = await world.events_named(session_id, "error")
    assert error.data["message"] == "the engine was interrupted"
    row = await turn_row(session_id, 1)
    assert (row.outcome, row.error) == ("aborted", None)
    await world.released(session_id)
