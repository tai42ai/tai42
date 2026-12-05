"""A hold's end: the task of the turn it runs is cancelled and has ended before the holder's run returns or is
cancelled itself, and a failure that task ends on other than its cancel is the hold's; an act a kind begins through
the hold on a task of its own lands or fails before the holder's run returns or is cancelled, and none begins after."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds.events import FinalMessage, MessageDeltaEvent, MessageFinalEvent, MessageText

from tai42_skeleton.sessions.actor import engine_turns, turns
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor.held import Hold, HoldEndedError, RunningTurn
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import ENGINE_ORIGIN, held_session, holding_until


class _TurnCleanupBroke(BaseException):
    """A failure no ``except Exception`` of the turn's run catches."""


def _turn_cleaning_up(cleaned: list[str], *, breaks: bool = False) -> Coroutine[Any, Any, None]:
    """A turn's run that waits until cancelled, then cleans up over several steps, records it in ``cleaned`` and,
    where it ``breaks``, raises ``_TurnCleanupBroke``."""

    async def run() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
            cleaned.append("turn")
            if breaks:
                raise _TurnCleanupBroke

    return run()


def _run_turn_on(holder: Holder, turn_run: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Make ``turn_run`` the task of the turn ``holder`` runs; that task."""
    turn = RunningTurn(
        number=1,
        command_id=1,
        input_id="i-1",
        door="d",
        principal="p",
        key=None,
        run_id="turn-s-1-1",
        started_at=datetime.now(UTC),
    )
    turn.task = asyncio.create_task(turn_run)
    holder.held.turn = turn
    return turn.task


async def _hold_ended_with_its_turn_running(
    monkeypatch: pytest.MonkeyPatch, turn_run: Coroutine[Any, Any, None]
) -> tuple[asyncio.Task[None], asyncio.Task[None]]:
    """A holder running a turn whose task runs ``turn_run``, its hold then told to end: the holder's task and the
    turn's."""
    ends = asyncio.Event()
    holder = holding_until(monkeypatch, Holder(held_session(Hold("token-s-1")), continued=True), ends)
    turn_task = _run_turn_on(holder, turn_run)
    holding = asyncio.create_task(holder.run())
    await asyncio.sleep(0)
    ends.set()
    return holding, turn_task


async def test_a_hold_s_end_returns_once_its_turn_s_task_has_run_its_cleanup_and_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[str] = []
    holding, turn_task = await _hold_ended_with_its_turn_running(monkeypatch, _turn_cleaning_up(cleaned))
    await asyncio.wait_for(holding, 5)
    assert turn_task.cancelled()
    assert cleaned == ["turn"]


async def test_a_turn_s_task_ending_on_a_failure_other_than_its_cancel_fails_the_hold_s_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cleaned: list[str] = []
    holding, turn_task = await _hold_ended_with_its_turn_running(monkeypatch, _turn_cleaning_up(cleaned, breaks=True))
    with pytest.raises(_TurnCleanupBroke):
        await asyncio.wait_for(holding, 5)
    assert turn_task.done()
    assert cleaned == ["turn"]


def _failing_on_a_lease_read_that_hangs(
    monkeypatch: pytest.MonkeyPatch, holder: Holder, ends: asyncio.Event, reading: asyncio.Event
) -> Holder:
    """``holder`` whose drain fails once ``ends`` is set, its hold's end then reading the lease: the read sets
    ``reading`` and never returns."""

    async def drain_failing() -> None:
        await ends.wait()
        raise RuntimeError("drain failed")

    async def lease_read_hanging() -> bool:
        reading.set()
        await asyncio.Event().wait()
        return False

    holding_until(monkeypatch, holder, ends)
    monkeypatch.setattr(holder, "_drain", drain_failing)
    monkeypatch.setattr(holder.held, "lease_is_lost", lease_read_hanging)
    return holder


async def test_a_holder_cancelled_while_its_end_reads_the_lease_ends_once_its_turn_s_task_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, reading = asyncio.Event(), asyncio.Event()
    holder = _failing_on_a_lease_read_that_hangs(
        monkeypatch, Holder(held_session(Hold("token-s-1")), continued=True), ends, reading
    )
    turn_task = _run_turn_on(holder, _turn_cleaning_up([]))
    holding = asyncio.create_task(holder.run())
    await asyncio.sleep(0)
    ends.set()
    await asyncio.wait_for(reading.wait(), 5)
    holding.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holding, 5)
    assert turn_task.cancelled()


def _turn_holding_its_first_cancel(holding: asyncio.Event) -> Coroutine[Any, Any, None]:
    """A turn's run that waits until cancelled, sets ``holding`` and holds that cancel: only a second cancel ends it."""

    async def run() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            holding.set()
        await asyncio.Event().wait()

    return run()


async def test_a_holder_cancelled_while_its_end_reads_the_lease_ends_its_turn_s_task_that_held_its_first_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, reading, holding_cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
    holder = _failing_on_a_lease_read_that_hangs(
        monkeypatch, Holder(held_session(Hold("token-s-1")), continued=True), ends, reading
    )
    turn_task = _run_turn_on(holder, _turn_holding_its_first_cancel(holding_cancel))
    holding = asyncio.create_task(holder.run())
    await asyncio.sleep(0)
    ends.set()
    await asyncio.wait_for(reading.wait(), 5)
    await asyncio.wait_for(holding_cancel.wait(), 5)
    holding.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holding, 5)
    assert turn_task.cancelled()


def _turn_breaking_on_its_second_cancel(cleaning: asyncio.Event) -> Coroutine[Any, Any, None]:
    """A turn's run that waits until cancelled, sets ``cleaning`` and cleans up until cancelled again, then raises
    ``_TurnCleanupBroke``."""

    async def run() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise _TurnCleanupBroke from None

    return run()


async def test_a_turn_s_failure_under_its_holder_s_cancel_is_the_hold_s_and_logged_as_the_cancel_takes_the_run(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cleaning = asyncio.Event()
    holding, turn_task = await _hold_ended_with_its_turn_running(
        monkeypatch, _turn_breaking_on_its_second_cancel(cleaning)
    )
    await asyncio.wait_for(cleaning.wait(), 5)
    holding.cancel()
    with caplog.at_level(logging.ERROR, logger=holder_module.__name__), pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holding, 5)
    assert isinstance(turn_task.exception(), _TurnCleanupBroke)
    (line,) = [record for record in caplog.records if record.name == holder_module.__name__]
    assert line.getMessage() == "session s-1: its holder was cancelled while ending on its failure"
    assert line.exc_info is not None
    assert isinstance(line.exc_info[1], _TurnCleanupBroke)


class _Gate:
    """An act's awaited step held shut: ``entered`` is set when the act reaches it, ``opened`` lets it go on."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.opened = asyncio.Event()

    async def passed(self) -> None:
        self.entered.set()
        await self.opened.wait()


class _Write:
    """A fenced write that records each statement it is given in ``landed``."""

    def __init__(self, landed: list[str]) -> None:
        self._landed = landed

    async def append(self, *args: Any) -> None:
        self._landed.append("append")

    async def write_command(self, session_id: str, kind: str, payload: dict[str, Any]) -> int:
        self._landed.append(kind)
        return 1


def _fence_gated(monkeypatch: pytest.MonkeyPatch, gate: _Gate, landed: list[str], *, lease_lost: bool = False) -> None:
    """Fenced writes whose lease renewal waits on ``gate``, then, where ``lease_lost``, finds the lease another's."""

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[_Write]:
        await gate.passed()
        if lease_lost:
            raise LeaseLostError(fence_ids[0])
        yield _Write(landed)

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)


def _delta_gated(monkeypatch: pytest.MonkeyPatch, gate: _Gate, landed: list[str]) -> None:
    """Deltas whose read of the newest logged event waits on ``gate``, each publish recorded in ``landed``."""

    async def newest_event_seq(session_id: str) -> int:
        await gate.passed()
        return 7

    async def publish_delta(event: Any, seq: int) -> None:
        landed.append("publish")

    monkeypatch.setattr(turns, "newest_event_seq", newest_event_seq)
    monkeypatch.setattr(turns, "publish_delta", publish_delta)


def _end_waits_on_acts(monkeypatch: pytest.MonkeyPatch, hold: Hold) -> asyncio.Event:
    """Set each time the hold's end takes the wait for the acts in flight through ``hold``."""
    waits = asyncio.Event()

    def acts_done() -> asyncio.Future[None]:
        waits.set()
        return Hold.acts_done(hold)

    monkeypatch.setattr(hold, "acts_done", acts_done)
    return waits


def _kind_holder(monkeypatch: pytest.MonkeyPatch, ends: asyncio.Event, *, engine_turn: bool = False) -> Holder:
    """A holder of a session with the open work ``w-1`` of turn 1 and, where ``engine_turn``, the engine's turn 1
    running; its hold drains until ``ends`` is set."""
    record = SimpleNamespace(open_work={"w-1": 1})
    held = held_session(Hold("token-s-1"), kind=SimpleNamespace(name="kind-a"), record=record)

    async def reread(write: Any = None) -> Any:
        return record

    monkeypatch.setattr(held, "reread", reread)
    if engine_turn:
        held.turn = RunningTurn(
            number=1,
            command_id=1,
            input_id=None,
            door="engine",
            principal="p",
            key=None,
            run_id="turn-s-1-1",
            started_at=datetime.now(UTC),
        )
    return holding_until(monkeypatch, Holder(held, continued=True), ends)


#: A fenced event a kind emits, and a delta.
_FINAL = MessageFinalEvent(frame_id="f-1", data=FinalMessage(text="whole"))
_DELTA = MessageDeltaEvent(frame_id="f-1", data=MessageText(text="part"))


def _kind_emit(holder: Holder, event: Any, *, engine_turn: bool) -> Callable[[], Coroutine[Any, Any, None]]:
    """An emit of ``event`` by the kind through the engine turn 1's runtime door, or through the open work ``w-1``'s."""
    if engine_turn:
        return lambda: holder.emit_for_turn(1, event)
    return lambda: holder.emit_for_work("w-1", event)


async def _first_of(task: asyncio.Task[Any], event: asyncio.Event) -> None:
    """Return once ``task`` is done or ``event`` is set."""
    setting = asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait_for(asyncio.wait({task, setting}, return_when=asyncio.FIRST_COMPLETED), 5)
    finally:
        setting.cancel()


class _GatedAct:
    """A holder run, a kind's act begun through its hold on a task of its own and held at a gate, the hold then told
    to end. ``landed`` records, in order, what the act landed and the run's end."""

    holding: asyncio.Task[None]
    acting: asyncio.Task[Any]

    def __init__(self, monkeypatch: pytest.MonkeyPatch, holder: Holder, ends: asyncio.Event, gate: _Gate) -> None:
        self.holder = holder
        self.gate = gate
        self.landed: list[str] = []
        self._ends = ends
        self.end_waits = _end_waits_on_acts(monkeypatch, holder.held.hold)

    async def hold_ended(self, act: Callable[[], Coroutine[Any, Any, Any]]) -> bool:
        """Begin ``act``, end the hold once ``act`` is at the gate; whether the holder's run was still pending once its
        end took the wait for the acts in flight, or its run ended."""
        self.holding = asyncio.create_task(self.holder.run())
        self.holding.add_done_callback(
            lambda task: self.landed.append("run cancelled" if task.cancelled() else "run returned")
        )
        await asyncio.sleep(0)
        self.acting = asyncio.create_task(act())
        await asyncio.wait_for(self.gate.entered.wait(), 5)
        self._ends.set()
        await _first_of(self.holding, self.end_waits)
        return not self.holding.done()

    async def gate_opened(self) -> None:
        """Open the gate and return once the act and the holder's run have both ended."""
        self.gate.opened.set()
        try:
            await asyncio.wait_for(asyncio.wait({self.holding, self.acting}), 5)
        finally:
            while not self.holding.done():
                # A run whose end never returns is killed as the stop's bound kills it, so the test fails and ends.
                self.holding.cancel()
                await asyncio.sleep(0)


@pytest.mark.parametrize("engine_turn", [True, False], ids=["engine turn", "open work"])
async def test_a_kind_s_fenced_event_begun_before_the_hold_s_end_lands_before_its_run_returns_and_none_after(
    monkeypatch: pytest.MonkeyPatch, engine_turn: bool
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends, engine_turn=engine_turn), ends, gate)
    _fence_gated(monkeypatch, gate, gated.landed)
    emit = _kind_emit(gated.holder, _FINAL, engine_turn=engine_turn)
    pending = await gated.hold_ended(emit)
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["append", "run returned"])
    assert gated.acting.result() is None
    with pytest.raises(HoldEndedError):
        await emit()
    assert gated.landed == ["append", "run returned"]


@pytest.mark.parametrize("engine_turn", [True, False], ids=["engine turn", "open work"])
async def test_a_kind_s_delta_begun_before_the_hold_s_end_is_published_before_its_run_returns_and_none_after(
    monkeypatch: pytest.MonkeyPatch, engine_turn: bool
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends, engine_turn=engine_turn), ends, gate)
    _delta_gated(monkeypatch, gate, gated.landed)
    emit = _kind_emit(gated.holder, _DELTA, engine_turn=engine_turn)
    pending = await gated.hold_ended(emit)
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["publish", "run returned"])
    assert gated.acting.result() is None
    with pytest.raises(HoldEndedError):
        await emit()
    assert gated.landed == ["publish", "run returned"]


async def test_a_kind_s_failure_begun_before_the_hold_s_end_is_written_before_its_run_returns_and_none_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends), ends, gate)
    _fence_gated(monkeypatch, gate, gated.landed)
    pending = await gated.hold_ended(lambda: gated.holder.fail_from_kind("engine_lost", "the engine broke"))
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["fail", "run returned"])
    assert gated.acting.result() is None
    with pytest.raises(HoldEndedError):
        await gated.holder.fail_from_kind("engine_lost", "the engine broke")
    assert gated.landed == ["fail", "run returned"]


async def test_an_engine_turn_s_opening_begun_before_the_hold_s_end_is_written_before_its_run_returns_then_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends), ends, gate)
    _fence_gated(monkeypatch, gate, gated.landed)

    async def nothing_logged(*args: Any, **kwargs: Any) -> None:
        return None

    async def identity(record: Any) -> object:
        return object()

    monkeypatch.setattr(engine_turns, "newest_event", nothing_logged)
    monkeypatch.setattr(engine_turns, "session_identity", identity)
    pending = await gated.hold_ended(lambda: gated.holder.open_engine_turn(ENGINE_ORIGIN, "f-1"))
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["engine_turn", "run returned"])
    with pytest.raises(ToolError, match=r"^engine turn f-1 was lost with its worker$"):
        await gated.acting


async def test_a_holder_cancelled_while_its_end_waits_on_an_act_in_flight_is_cancelled_once_the_act_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends, engine_turn=True), ends, gate)
    _fence_gated(monkeypatch, gate, gated.landed)
    emit = _kind_emit(gated.holder, _FINAL, engine_turn=True)
    assert await gated.hold_ended(emit)
    gated.end_waits.clear()
    gated.holding.cancel()
    await _first_of(gated.holding, gated.end_waits)
    pending = not gated.holding.done()
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["append", "run cancelled"])
    assert gated.acting.result() is None


async def test_an_act_in_flight_whose_lease_another_took_fails_to_its_kind_and_the_hold_s_end_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends, gate = asyncio.Event(), _Gate()
    gated = _GatedAct(monkeypatch, _kind_holder(monkeypatch, ends, engine_turn=True), ends, gate)
    _fence_gated(monkeypatch, gate, gated.landed, lease_lost=True)
    emit = _kind_emit(gated.holder, _FINAL, engine_turn=True)
    pending = await gated.hold_ended(emit)
    await gated.gate_opened()
    assert (pending, gated.landed) == (True, ["run returned"])
    with pytest.raises(LeaseLostError):
        await gated.acting
