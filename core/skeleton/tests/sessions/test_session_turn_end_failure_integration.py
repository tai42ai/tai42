"""A turn whose run or end fails, on a REAL Postgres and Redis: the hold ends on it and the next holder ends the turn.

The end is one write — ``turn.ended``, the session's state, the command done and the row's terminal — so a failure
inside it leaves the turn open in the log, and the next holder ends it ``worker lost`` and never runs it again.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    BackgroundFinishedEvent,
    EngineState,
    FinalMessage,
    KindEvent,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    SessionRuntimeRefusedError,
    TurnRuntime,
    TurnUsage,
    UsageEvent,
    WorkFinished,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until

from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import opening, turn_end, turns
from tai42_skeleton.sessions.actor.held import HeldSession, HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.writes import LeaseLostError, SessionWrite

from .conftest import (
    ENGINE_ORIGIN,
    LISTENER_LOST,
    SessionWorld,
    commands_taken_and_done,
    hold_ended,
    holder_failures,
    later_failure_lines,
    lease_until,
    listener_fails,
    pending_fails,
    taken_by_the_next_holder,
    the_first_append_of_fails,
    turn_held_open,
    turn_row,
    until_commands_done,
    wrap_the_run_index_store,
)

pytestmark = pytest.mark.integration

_WORKER_LOST = {"stopped": True, "cause": "worker lost", "duration_ms": 0}


class _FirstTerminalFails:
    """The runs index with its first in-transaction terminal write failing; every other call passes through."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.failed = False

    def __getattr__(self, name: str) -> Any:
        operation = getattr(self._store, name)
        if name != "update_outcome_in":
            return operation

        async def failing_once(*args: Any, **kwargs: Any) -> Any:
            if not self.failed:
                self.failed = True
                raise RuntimeError("run index down")
            return await operation(*args, **kwargs)

        return failing_once


@pytest.fixture
def terminal_fails_once(monkeypatch: pytest.MonkeyPatch) -> _FirstTerminalFails:
    return wrap_the_run_index_store(monkeypatch, turn_end, _FirstTerminalFails)


async def _taken_over_idle(world: SessionWorld, session_id: str) -> Holder:
    """The lost hold's lease lapsed and the next holder taken, the kind reporting its engine ``idle``.

    The kind's ``runtime`` is the next holder's from its ``attach`` on.
    """

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        world.kind.runtime = rt
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    return await taken_by_the_next_holder(session_id)


def _final(text: str) -> MessageFinalEvent:
    return MessageFinalEvent(frame_id=f"m-{text}", data=FinalMessage(text=text))


async def _ended_worker_lost_and_released(world: SessionWorld, session_id: str, holder: Holder) -> None:
    """Turn 1 ended ``worker lost`` with its logged usage, its input done, the engine down before the release."""
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert (ended.turn, ended.data) == (1, _WORKER_LOST)
    await world.released(session_id)
    row = await turn_row(session_id, 1)
    assert row.outcome == "aborted"
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (3, 5, 0.25)
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    assert await world.state(session_id) == "idle"
    assert world.kind.calls.count("shutdown") == 1
    assert world.kind.calls.index("shutdown") > world.kind.calls.index("attach")
    assert holder.held.engine_up is False
    assert world.kind.calls.count("turn hello") == 1


async def test_an_input_turn_whose_end_write_fails_ends_the_hold_and_the_next_holder_ends_it_worker_lost(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    the_first_append_of_fails(monkeypatch, "turn.ended")
    caplog.set_level(logging.ERROR)
    session_id, _, task = await turn_held_open(world, "hello")
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "database connection reset"
    assert holder_failures(caplog, session_id) == [failure]
    names = await world.event_names(session_id)
    assert (names.count("turn.started"), names.count("turn.ended")) == (1, 0)
    assert world.kind.calls.count("turn hello") == 1
    holder = await _taken_over_idle(world, session_id)
    await _ended_worker_lost_and_released(world, session_id, holder)
    assert (await world.event_names(session_id)).count("turn.started") == 1


async def test_a_turn_ended_worker_lost_takes_its_own_logged_usage_and_never_its_work_s(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    the_first_append_of_fails(monkeypatch, "turn.ended")
    caplog.set_level(logging.ERROR)
    world.kind.start_work = "w1"
    session_id, _, task = await turn_held_open(world, "hello")
    world.kind.hold_turn.set()
    assert isinstance(await hold_ended(task), RuntimeError)
    work_usage = UsageEvent(frame_id="fw-usage", data=TurnUsage(input_tokens=1, output_tokens=2, cost_usd=0.5))

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        world.kind.runtime = rt
        await rt.work("w1").emit(work_usage)
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert (ended.turn, ended.data) == (1, _WORKER_LOST)
    row = await turn_row(session_id, 1)
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (4, 7, 0.75)


async def test_a_kind_s_failure_written_while_a_turn_runs_whose_end_write_fails_is_executed_by_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    the_first_append_of_fails(monkeypatch, "turn.ended")
    caplog.set_level(logging.WARNING)
    session_id, _, task = await turn_held_open(world, "hello")
    await listener_fails(world)
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "database connection reset"
    assert holder_failures(caplog, session_id) == [failure]
    assert "session.failed" not in await world.event_names(session_id)
    assert await pending_fails(session_id) != []
    await _taken_over_idle(world, session_id)
    (executed,) = await world.until_event(session_id, "session.failed")
    assert executed.data == LISTENER_LOST
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert names[-1] == "session.failed"
    assert names.index("turn.ended") < names.index("session.failed")
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert (ended.turn, ended.data) == (1, _WORKER_LOST)
    assert await pending_fails(session_id) == []
    assert await world.state(session_id) == "failed"


async def test_an_input_turn_whose_row_terminal_fails_rolls_its_end_back_whole_and_the_next_holder_ends_it(
    world: SessionWorld, terminal_fails_once: _FirstTerminalFails
) -> None:
    session_id, _, task = await turn_held_open(world, "hello")
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "run index down"
    assert terminal_fails_once.failed
    assert "turn.ended" not in await world.event_names(session_id)
    assert (await turn_row(session_id, 1)).outcome == "running"
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]
    holder = await _taken_over_idle(world, session_id)
    await _ended_worker_lost_and_released(world, session_id, holder)


def _reread_fails_once_after_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """The holder's first record read outside a write after turn 1's ``turn.ended`` committed fails."""
    append = writes.SessionWrite.append
    reread = HeldSession.reread
    committed: list[str] = []
    failed: list[str] = []

    async def noting_the_end(
        self: writes.SessionWrite,
        session_id: str,
        turn: int,
        event: str,
        data: Any,
        frame_id: str | None = None,
        *,
        work_id: str | None = None,
    ) -> Any:
        logged = await append(self, session_id, turn, event, data, frame_id, work_id=work_id)
        if event == "turn.ended":
            committed.append(event)
        return logged

    async def failing_after_the_end(self: HeldSession, write: writes.SessionWrite | None = None) -> Any:
        if committed and write is None and not failed:
            failed.append("reread")
            raise RuntimeError("record read failed")
        return await reread(self, write)

    monkeypatch.setattr(writes.SessionWrite, "append", noting_the_end)
    monkeypatch.setattr(HeldSession, "reread", failing_after_the_end)


async def test_an_input_turn_whose_record_read_fails_after_its_end_committed_ends_the_hold_with_the_end_whole(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _reread_fails_once_after_the_end(monkeypatch)
    caplog.set_level(logging.ERROR)
    session_id, _, task = await turn_held_open(world, "hello")
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "record read failed"
    assert holder_failures(caplog, session_id) == [failure]
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.turn == 1
    assert (await turn_row(session_id, 1)).outcome == "success"
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]


async def test_a_turn_ended_whole_before_its_hold_failed_has_its_idle_engine_brought_down_by_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reread_fails_once_after_the_end(monkeypatch)
    session_id, _, task = await turn_held_open(world, "hello")
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert str(failure) == "record read failed"
    assert "shutdown" not in world.kind.calls
    holder = await _taken_over_idle(world, session_id)
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == 1
    assert world.kind.calls.index("shutdown") > world.kind.calls.index("attach")
    assert holder.held.engine_up is False
    assert await world.state(session_id) == "idle"


async def test_an_input_turn_whose_error_write_fails_ends_the_hold_with_its_task_settled(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = asyncio.Event()

    async def broken_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        await park_until(release)
        raise RuntimeError("engine broke")
        yield  # pragma: no cover - makes this a generator

    async def write_error_fails(*_args: Any) -> None:
        raise RuntimeError("log down")

    world.kind.turn = broken_turn  # type: ignore[method-assign]
    monkeypatch.setattr(turns, "write_error", write_error_fails)
    caplog.set_level(logging.ERROR)
    session_id = await world.opened()
    await world.send(session_id, "hello")
    await world.until_event(session_id, "turn.started")
    holder, task = _HOLDERS[session_id]
    turn = holder.held.turn
    assert turn is not None
    assert turn.task is not None
    release.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "log down"
    assert turn.task.done()
    assert turn.task.exception() is None
    assert turn.failure is failure
    gc.collect()
    assert [record for record in caplog.records if "never retrieved" in record.getMessage()] == []


async def _engine_turn_whose_end_fails(world: SessionWorld, session_id: str) -> tuple[Holder, int]:
    """The engine turn opened on ``session_id`` whose end raises its failure to the kind; its holder, its number."""
    holder, task = _HOLDERS[session_id]
    turn: TurnRuntime = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    with pytest.raises(RuntimeError, match=r"^run index down$"):
        await turn.end()
    assert holder.held.turn is None
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "run index down"
    return holder, turn.turn


async def _engine_turn_ended_worker_lost(world: SessionWorld, session_id: str, number: int) -> None:
    """Engine turn ``number`` ended ``worker lost``, the drain's done on its command, its row aborted; each turn before
    it ended."""
    ends = await world.until_event(session_id, "turn.ended", count=number)
    (ended,) = [event for event in ends if event.turn == number]
    assert ended.data == _WORKER_LOST
    await until_commands_done(world, session_id, "engine_turn")
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]
    assert (await turn_row(session_id, number)).outcome == "aborted"


async def test_an_engine_turn_whose_end_fails_ends_the_hold_and_the_next_holder_keeps_the_engine_kept_running(
    world: SessionWorld, terminal_fails_once: _FirstTerminalFails
) -> None:
    session_id = await world.opened(keep_running=True)
    _, number = await _engine_turn_whose_end_fails(world, session_id)
    holder = await _taken_over_idle(world, session_id)
    await _engine_turn_ended_worker_lost(world, session_id, number)
    assert "shutdown" not in world.kind.calls
    assert holder.held.engine_up is True
    assert not holder.held.hold.ended
    with pytest.raises(SessionRuntimeRefusedError, match=rf"^turn {number} ended$"):
        await holder.runtime.open_turn(ENGINE_ORIGIN, "fe1")


async def test_an_engine_turn_whose_end_fails_with_nothing_holding_the_engine_has_it_brought_down_by_the_next_holder(
    world: SessionWorld, terminal_fails_once: _FirstTerminalFails
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    terminal_fails_once.failed = True
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    terminal_fails_once.failed = False
    turn: TurnRuntime = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await world.runtime.work("w1").emit(
        BackgroundFinishedEvent(frame_id="fw1", data=WorkFinished(work_id="w1", ok=True, result="done"))
    )
    holder, task = _HOLDERS[session_id]
    with pytest.raises(RuntimeError, match=r"^run index down$"):
        await turn.end()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert "shutdown" not in world.kind.calls
    taken = await _taken_over_idle(world, session_id)
    await _engine_turn_ended_worker_lost(world, session_id, turn.turn)
    await world.released(session_id)
    assert world.kind.calls.count("shutdown") == 1
    assert world.kind.calls.index("shutdown") > world.kind.calls.index("attach")
    assert taken.held.engine_up is False
    assert holder is not taken


async def test_a_hold_stopped_on_its_turn_s_failure_refuses_its_open_work_s_writes_and_the_next_holder_takes_them(
    world: SessionWorld, terminal_fails_once: _FirstTerminalFails
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    terminal_fails_once.failed = True
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    terminal_fails_once.failed = False
    stopped = world.runtime
    _, number = await _engine_turn_whose_end_fails(world, session_id)
    held_until = await lease_until(session_id)
    with pytest.raises(SessionRuntimeRefusedError) as refused:
        await stopped.work("w1").emit(_final("after the stop"))
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert await lease_until(session_id) == held_until
    assert "after the stop" not in await world.final_texts(session_id)
    await _taken_over_idle(world, session_id)
    await _engine_turn_ended_worker_lost(world, session_id, number)
    await world.runtime.work("w1").emit(_final("under the next holder"))
    assert "under the next holder" in await world.final_texts(session_id)


async def test_a_hold_whose_work_failed_reports_its_first_failure_and_logs_a_later_one_beside_it(
    world: SessionWorld,
    terminal_fails_once: _FirstTerminalFails,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    session_id, holder, task = await turn_held_open(world, "hello")
    lease_lost = LeaseLostError(session_id)
    end_hold_on = holder.held.end_hold_on
    reported: list[BaseException] = []

    def then_the_lease_lost(failure: BaseException) -> None:
        end_hold_on(failure)
        if not reported:
            reported.append(lease_lost)
            end_hold_on(lease_lost)

    monkeypatch.setattr(holder.held, "end_hold_on", then_the_lease_lost)
    world.kind.hold_turn.set()
    failure = await hold_ended(task)
    assert isinstance(failure, RuntimeError)
    assert str(failure) == "run index down"
    later = later_failure_lines(caplog)
    assert later == [f"session {session_id}: the hold already ended on {failure!r}; a later failure: {lease_lost!r}"]
    assert [record for record in caplog.records if "no longer this holder's; it stops" in record.getMessage()] == []


def _followed_by_a_fenced_write(end_writer: Any, written: list[str]) -> Any:
    """``end_writer`` with a fenced write of the same hold made after it raised, ``written`` noting the hold its raise
    ended refused it without waiting on the writes lock, then its raise raised on."""

    async def ended_then_written(held: HeldSession, *args: Any, **kwargs: Any) -> None:
        try:
            await end_writer(held, *args, **kwargs)
        except Exception:
            async with asyncio.timeout(WAIT_TIMEOUT_S):
                try:
                    async with held.fenced():
                        written.append("fenced write")
                except HoldEndedError:
                    written.append("fenced write refused")
            raise

    return ended_then_written


async def test_a_turn_s_end_read_that_raises_commits_nothing_and_fails_the_turn_with_its_raise(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    broke = RuntimeError("the end's read broke")

    def read_broken(*args: Any, **kwargs: Any) -> Any:
        raise broke

    session_id, holder, task = await turn_held_open(world, "hello")
    written: list[str] = []
    monkeypatch.setattr(turns, "_turn_end", read_broken)
    monkeypatch.setattr(turns, "write_turn_end", _followed_by_a_fenced_write(turns.write_turn_end, written))
    turn = holder.held.turn
    assert turn is not None
    world.kind.hold_turn.set()
    assert await hold_ended(task) is broke
    assert turn.failure is broke
    assert written == ["fenced write refused"]
    names = await world.event_names(session_id)
    assert (names.count("turn.started"), names.count("turn.ended")) == (1, 0)
    assert await world.state(session_id) == "running"
    assert (await turn_row(session_id, 1)).outcome == "running"
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]


async def test_a_take_over_s_end_whose_also_raises_commits_nothing_and_the_take_over_raises_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    session_id, _, task = await turn_held_open(world, "hello")
    the_first_append_of_fails(monkeypatch, "turn.ended")
    world.kind.hold_turn.set()
    assert isinstance(await hold_ended(task), RuntimeError)
    broke = RuntimeError("the end's also broke")

    async def also_broken(write: SessionWrite) -> None:
        raise broke

    end_writer = opening.write_turn_end

    async def with_also_broken(held: HeldSession, *args: Any, also: Any = None) -> None:
        await end_writer(held, *args, also=also_broken)

    written: list[str] = []
    monkeypatch.setattr(opening, "write_turn_end", _followed_by_a_fenced_write(with_also_broken, written))
    holder = await _taken_over_idle(world, session_id)
    _, next_task = _HOLDERS[session_id]
    assert await hold_ended(next_task) is broke
    assert holder_failures(caplog, session_id)[-1] is broke
    assert written == ["fenced write refused"]
    names = await world.event_names(session_id)
    assert (names.count("turn.started"), names.count("turn.ended")) == (1, 0)
    assert await world.state(session_id) == "running"
    assert (await turn_row(session_id, 1)).outcome == "running"
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]
    assert holder.held.hold.ended
