"""A hold's end: the task of the turn it runs is cancelled and has ended before the holder's run returns or is
cancelled itself, and a failure that task ends on other than its cancel is the hold's."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import UTC, datetime
from typing import Any

import pytest

from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor.held import Hold, RunningTurn
from tai42_skeleton.sessions.actor.holder import Holder

from .conftest import held_session, holding_until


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
