"""A session's end met by its holder on a REAL Postgres and Redis: the deadline read first, an expiry, a forced close,
a deadline that passes during a kind's call outside a turn, and the removal of one whose agent is gone.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from tai42_contract.agent_kinds import HoldEnded, SessionRuntime, ShutdownResult, TurnRuntime
from tai42_contract.sessions import AgentTemplateBody
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session, move_session_version, stop_session
from tai42_skeleton.sessions.actor.compute import compute_state
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.writes import LeaseLostError, SessionWrite

from .conftest import (
    SessionWorld,
    commands_taken_and_done,
    hold_ended,
    holder_lost,
    moment_past,
    notifications_on_the_real_redis,
    owner_notices,
    taken_by_another_worker,
    walked,
)

pytestmark = pytest.mark.integration


async def _expire_in(session_id: str, seconds: float, cause: str | None = None) -> None:
    """Put ``session_id``'s deadline ``seconds`` ahead, its ``expiry_cause`` ``cause`` where given."""
    async with skeleton_transaction() as conn:
        await conn.execute(
            "UPDATE sessions SET expires_at = now() + make_interval(secs => %s), "
            "expiry_cause = coalesce(%s, expiry_cause) WHERE id = %s",
            (seconds, cause, session_id),
        )


async def _a_queued_input_past_the_deadline(world: SessionWorld, cause: str | None = None) -> tuple[str, str]:
    """A session whose running turn ends after its deadline passed, an input queued behind it; the deadline's
    cause ``cause`` where given."""
    session_id = await world.opened()
    await world.turn_held(session_id, "first")
    queued = await world.send(session_id, "second")
    assert queued["turn"] is None
    await _expire_in(session_id, 0.3, cause)
    await asyncio.sleep(0.5)
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")
    return session_id, str(queued["input_id"])


async def _expire_commands_and_the_input_taker(session_id: str, input_id: str) -> tuple[list[tuple[bool, str]], str]:
    """The session's ``expire`` commands as ``(done, taken_by)``, and the holder that took the queued input."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT done_at IS NOT NULL, taken_by FROM session_commands WHERE session_id = %s AND kind = 'expire'",
            (session_id,),
        )
        expires = [(bool(done), str(taken_by)) for done, taken_by in await cursor.fetchall()]
        cursor = await conn.execute(
            "SELECT taken_by FROM session_commands WHERE session_id = %s AND kind = 'input'"
            " AND payload->>'input_id' = %s",
            (session_id, input_id),
        )
        (taker,) = await cursor.fetchone()
    return expires, str(taker)


async def test_an_input_queued_past_the_deadline_is_dropped_once_by_the_expire_read_first(world: SessionWorld) -> None:
    session_id, input_id = await _a_queued_input_past_the_deadline(world)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    dropped = [
        event for event in await world.events_named(session_id, "input.dropped") if event.data["input_id"] == input_id
    ]
    assert [event.data["cause"] for event in dropped] == ["expired"]
    expires, holder = await _expire_commands_and_the_input_taker(session_id, input_id)
    assert expires == [(True, holder)]


async def test_an_expire_read_first_that_fails_writes_its_error_and_the_input_is_dropped_once(
    world: SessionWorld,
) -> None:
    async def failing_sleep(sandbox_session_id: str) -> None:
        raise RuntimeError("provider down")

    world.sandbox.sleep_session = failing_sleep  # type: ignore[method-assign]
    session_id, input_id = await _a_queued_input_past_the_deadline(world)
    (failed,) = await world.until_event(session_id, "error")
    assert (failed.turn, failed.data) == (0, {"code": "expire_failed", "message": "provider down"})
    await world.released(session_id)
    events = await world.events(session_id)
    dropped = [event for event in events if event.event == "input.dropped" and event.data["input_id"] == input_id]
    assert [event.data["cause"] for event in dropped] == ["expired"]
    assert "session.expired" not in [event.event for event in events]
    assert [event.data["code"] for event in events if event.event == "error"] == ["expire_failed"]
    expires, holder = await _expire_commands_and_the_input_taker(session_id, input_id)
    assert expires == [(True, holder)]


async def test_the_holder_s_deadline_check_expires_the_session_for_the_record_s_cause(world: SessionWorld) -> None:
    session_id, input_id = await _a_queued_input_past_the_deadline(world, "account_ended")
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)

    expired = await world.events_named(session_id, "session.expired")
    assert [event.data["cause"] for event in expired] == ["account_ended"]
    expires, holder = await _expire_commands_and_the_input_taker(session_id, input_id)
    assert expires == [(True, holder)]


async def test_the_walk_expires_the_session_for_the_record_s_cause(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    await _expire_in(session_id, -1, "account_ended")

    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)

    expired = await world.events_named(session_id, "session.expired")
    assert [event.data["cause"] for event in expired] == ["account_ended"]
    assert await commands_taken_and_done(session_id, "expire") == [(True, True)]


async def _an_engine_turn_ended_at_its_interrupt(world: SessionWorld) -> str:
    """A ``keep_running`` session whose engine turn runs, the engine ending it when the holder interrupts it."""
    session_id, turn = await world.opened_with_an_engine_turn()

    async def interrupt(rt: SessionRuntime) -> None:
        world.kind.calls.append("interrupt")
        await turn.end()

    world.kind.interrupt = interrupt  # type: ignore[method-assign]
    return session_id


async def test_an_expiry_stops_an_engine_turn_through_its_interrupt_and_its_end(world: SessionWorld) -> None:
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    await _expire_in(session_id, -1)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    names = await world.event_names(session_id)
    assert names[names.index("turn.started") :] == ["turn.started", "turn.ended", "session.expired"]
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert "interrupt" in world.kind.calls


async def test_a_forced_close_stops_an_engine_turn_through_its_interrupt_and_its_end(world: SessionWorld) -> None:
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    await close_session(session_id, force=True)
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    assert "interrupt" in world.kind.calls


async def test_a_stop_ends_an_engine_turn_through_its_interrupt_and_its_end(world: SessionWorld) -> None:
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    assert await stop_session(session_id) == {"turn": 1}
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    await world.idle(session_id)
    assert await commands_taken_and_done(session_id, "stop") == [(True, True)]


def _shutdown_failing_first(world: SessionWorld, cause: str | None, hold: asyncio.Event | None = None) -> list[str]:
    """Have the kind's first ``kind.shutdown`` fail with ``cause``, every later one succeed; each call runs until
    ``hold`` is set, or 0.2 s without one. The list records each call's start and end."""
    calls: list[str] = []

    async def shutdown(rt: SessionRuntime) -> ShutdownResult:
        number = sum(1 for call in calls if call == "start") + 1
        calls.append("start")
        if hold is None:
            await asyncio.sleep(0.2)
        else:
            await park_until(hold)
        calls.append("end")
        return ShutdownResult(failure=cause if number == 1 else None)

    world.kind.shutdown = shutdown  # type: ignore[method-assign]
    return calls


async def test_an_expiry_of_an_engine_turn_shuts_the_engine_down_once_and_tells_its_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    calls = _shutdown_failing_first(world, "boom")
    await _expire_in(session_id, -1)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert calls == ["start", "end"]
    assert [event.data for event in events if event.event == "kind.shutdown_failed"] == [{"cause": "boom"}]
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    (notice,) = await owner_notices(session_id)
    assert "its engine's shutdown failed: boom" in notice


async def test_an_engine_turn_the_kind_ends_from_its_own_task_meets_one_shutdown_at_the_expiry(
    world: SessionWorld,
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    ending: list[asyncio.Task[None]] = []

    async def end_later() -> None:
        await asyncio.sleep(0.1)
        await turn.end()

    async def interrupt(rt: SessionRuntime) -> None:
        ending.append(asyncio.create_task(end_later()))

    world.kind.interrupt = interrupt  # type: ignore[method-assign]
    calls = _shutdown_failing_first(world, None)
    await _expire_in(session_id, -1)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await asyncio.gather(*ending)
    assert calls == ["start", "end"]


async def test_an_input_turn_ending_past_its_deadline_leaves_the_shutdown_to_the_expire(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await world.opened()
    await world.turn_held(session_id, "first")
    await _expire_in(session_id, -1)
    calls = _shutdown_failing_first(world, "boom")
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    assert calls == []
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    events = await world.events(session_id)
    assert calls == ["start", "end"]
    assert [event.data for event in events if event.event == "kind.shutdown_failed"] == [{"cause": "boom"}]
    assert "session.failed" not in [event.event for event in events]
    (notice,) = await owner_notices(session_id)
    assert "its engine's shutdown failed: boom" in notice


async def test_a_forced_close_of_an_engine_turn_shuts_the_engine_down_once_and_tells_its_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    calls = _shutdown_failing_first(world, "boom")
    await close_session(session_id, force=True)
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert calls == ["start", "end"]
    assert [event.data for event in events if event.event == "kind.shutdown_failed"] == [{"cause": "boom"}]
    assert names.index("kind.shutdown_failed") < names.index("session.closed")
    (notice,) = await owner_notices(session_id)
    assert "was closed; its engine's shutdown failed: boom" in notice


async def test_an_expiry_that_stops_a_turn_writes_only_its_own_commands(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[int] = []
    take, done = SessionWrite.take, SessionWrite.done

    async def taking(write: SessionWrite, command_id: int, token: str) -> None:
        written.append(command_id)
        await take(write, command_id, token)

    async def marking_done(write: SessionWrite, command_id: int) -> None:
        written.append(command_id)
        await done(write, command_id)

    monkeypatch.setattr(SessionWrite, "take", taking)
    monkeypatch.setattr(SessionWrite, "done", marking_done)
    session_id = await _an_engine_turn_ended_at_its_interrupt(world)
    await _expire_in(session_id, -1)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT id FROM session_commands WHERE session_id = %s", (session_id,))
        rows = {int(command_id) for (command_id,) in await cursor.fetchall()}
    assert written
    assert set(written) <= rows
    assert await commands_taken_and_done(session_id, "stop") == []


async def _an_engine_turn_whose_end_waits(world: SessionWorld) -> tuple[str, TurnRuntime, asyncio.Event]:
    """A ``keep_running`` session whose engine turn runs, its ``interrupt`` recorded and the turn left running."""
    session_id, turn = await world.opened_with_an_engine_turn()
    interrupted = asyncio.Event()

    async def interrupt(rt: SessionRuntime) -> None:
        interrupted.set()

    world.kind.interrupt = interrupt  # type: ignore[method-assign]
    return session_id, turn, interrupted


async def _lease_lost_before_the_turn_ends(
    world: SessionWorld, session_id: str, turn: TurnRuntime, interrupted: asyncio.Event
) -> None:
    """Once the holder interrupted the turn and waits for its end, another worker takes the hold; the end raises."""
    await asyncio.wait_for(interrupted.wait(), timeout=WAIT_TIMEOUT_S)
    holder = held_here(session_id)
    assert holder is not None
    sender = asyncio.create_task(holder.until_answered(0, asyncio.get_running_loop().create_future()))
    await taken_by_another_worker(session_id)
    with pytest.raises(HoldEnded) as refused:
        await turn.end()
    assert isinstance(refused.value.__cause__, LeaseLostError)
    await world.released(session_id)
    await asyncio.wait_for(sender, timeout=WAIT_TIMEOUT_S)
    assert holder.held.hold.ended
    assert holder.held.turn is None
    assert await world.event_names(session_id) == ["session.opened", "turn.started"]


async def test_an_expiry_waiting_on_an_engine_turn_whose_lease_is_lost_ends_the_hold(world: SessionWorld) -> None:
    session_id, turn, interrupted = await _an_engine_turn_whose_end_waits(world)
    await _expire_in(session_id, -1)
    await walked(session_id)
    await _lease_lost_before_the_turn_ends(world, session_id, turn, interrupted)


async def test_a_forced_close_waiting_on_an_engine_turn_whose_lease_is_lost_ends_the_hold(world: SessionWorld) -> None:
    session_id, turn, interrupted = await _an_engine_turn_whose_end_waits(world)
    await close_session(session_id, force=True)
    await _lease_lost_before_the_turn_ends(world, session_id, turn, interrupted)


async def _row(session_id: str) -> tuple[str, str]:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT holder, state FROM sessions WHERE id = %s", (session_id,))
        (holder, state) = await cursor.fetchone()
    return str(holder), str(state)


async def _hold_lost_during_the_shutdown(world: SessionWorld, session_id: str, shutdowns: int) -> None:
    """Once the holder is in ``kind.shutdown``, another worker takes the hold; the renewal ends it, then the shutdown
    returns, and the holder's task ends clean."""

    async def shutting_down() -> bool:
        return world.kind.calls.count("shutdown") > shutdowns

    await poll_until(shutting_down)
    holder, task = _HOLDERS[session_id]
    await taken_by_another_worker(session_id)
    await world.until_hold_ended(holder)
    world.kind.hold_shutdown.set()
    assert await hold_ended(task) is None


def _holder_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("tai42_skeleton.sessions")
    ]


@pytest.fixture
def short_lease(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    caplog.set_level(logging.WARNING)


async def test_an_expiry_whose_hold_ends_during_the_shutdown_sleeps_no_compute_and_writes_nothing(
    world: SessionWorld, short_lease: None, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened(keep_running=True)
    shutdowns = world.kind.calls.count("shutdown")
    world.kind.hold_shutdown.clear()
    await _expire_in(session_id, -1)
    await walked(session_id)
    await _hold_lost_during_the_shutdown(world, session_id, shutdowns)
    assert world.sandbox.destroyed == []
    names = await world.event_names(session_id)
    assert "session.expired" not in names
    assert "error" not in names
    assert _holder_warnings(caplog) == [f"session {session_id}: the lease is no longer this holder's; it stops"]
    assert await _row(session_id) == ("another-worker", "idle")


async def test_a_sleep_whose_hold_ends_during_the_shutdown_sleeps_no_compute_and_writes_nothing(
    world: SessionWorld, short_lease: None, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    world.kind.hold_shutdown.clear()
    await moment_past(session_id, "idle")
    await walked(session_id)
    await _hold_lost_during_the_shutdown(world, session_id, shutdowns)
    assert world.sandbox.destroyed == []
    names = await world.event_names(session_id)
    assert "session.asleep" not in names
    assert "error" not in names
    assert _holder_warnings(caplog) == [f"session {session_id}: the lease is no longer this holder's; it stops"]
    assert await _row(session_id) == ("another-worker", "idle")


async def test_a_close_whose_hold_ends_during_the_shutdown_destroys_no_compute_and_writes_nothing_more(
    world: SessionWorld, short_lease: None, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    shutdowns = world.kind.calls.count("shutdown")
    world.kind.hold_shutdown.clear()
    await close_session(session_id)
    await _hold_lost_during_the_shutdown(world, session_id, shutdowns)
    assert session_id not in world.sandbox.destroyed
    names = await world.event_names(session_id)
    assert "session.closed" not in names
    assert "error" not in names
    assert _holder_warnings(caplog) == [f"session {session_id}: the lease is no longer this holder's; it stops"]
    assert await _row(session_id) == ("another-worker", "closing")


async def _expired_asleep(session_id: str) -> None:
    """``session_id`` is ``expired``, its compute asleep."""
    record = await read_record(session_id)
    assert record is not None
    assert record.state == "expired"
    assert await compute_state(record.sandbox_session_id) == "asleep"


async def test_a_start_that_raises_once_the_deadline_passed_drops_the_input_expired_and_fails_nothing(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    session_id, sending = await world.input_held_in_its_start("hi")
    await moment_past(session_id, "expires_at")
    world.kind.start_raises = "engine down"
    world.kind.hold_start.set()
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    sent = await asyncio.wait_for(sending, WAIT_TIMEOUT_S)
    assert sent["turn"] is None
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert [event.data["cause"] for event in events if event.event == "input.dropped"] == ["expired"]
    assert "session.failed" not in names
    assert "turn.started" not in names
    assert names.index("input.dropped") < names.index("session.expired")
    assert [
        warning for warning in _holder_warnings(caplog) if "the kind raised on a session that has ended" in warning
    ] == [
        f"session {session_id}: the kind raised on a session that has ended; nothing written: "
        "RuntimeError('engine down')"
    ]
    await _expired_asleep(session_id)


async def test_a_take_over_of_a_keep_running_session_past_its_deadline_starts_no_engine(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    await holder_lost(session_id)
    starts = world.kind.calls.count("start")
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    assert world.kind.calls.count("start") == starts
    await _expired_asleep(session_id)


async def _deadline_passed_during_the_first_shutdown(
    world: SessionWorld, session_id: str, release: asyncio.Event, calls: list[str]
) -> None:
    """Once the first ``kind.shutdown`` runs, ``session_id``'s deadline passes and the shutdown returns its failure."""

    async def shutting_down() -> bool:
        return bool(calls)

    await poll_until(shutting_down)
    await moment_past(session_id, "expires_at")
    release.set()


async def _expired_with_the_shutdown_s_failure_told(world: SessionWorld, session_id: str, cause: str) -> None:
    """``session_id`` expired, asleep, failed by nothing, its shutdown's failure told once before its expiry."""
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert [event.data for event in events if event.event == "kind.shutdown_failed"] == [{"cause": cause}]
    assert "session.failed" not in names
    assert names.index("kind.shutdown_failed") < names.index("session.expired")
    (notice,) = await owner_notices(session_id)
    assert f"its engine's shutdown failed: {cause}" in notice
    await _expired_asleep(session_id)


async def test_an_engine_s_end_between_turns_whose_shutdown_fails_past_the_deadline_tells_the_owner_and_fails_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await world.opened()
    await world.released(session_id)
    release = asyncio.Event()
    calls = _shutdown_failing_first(world, "boom", release)
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await _deadline_passed_during_the_first_shutdown(world, session_id, release, calls)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await _expired_with_the_shutdown_s_failure_told(world, session_id, "boom")


async def test_a_version_move_whose_shutdown_fails_once_the_deadline_passed_notifies_the_owner_and_fails_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications_on_the_real_redis(monkeypatch)
    session_id = await world.opened()
    await agent_template_store().save_version(world.agent, AgentTemplateBody(kind=world.kind.name, instructions="v2"))
    await world.released(session_id)
    release = asyncio.Event()
    calls = _shutdown_failing_first(world, "boom", release)
    await move_session_version(session_id)
    await _deadline_passed_during_the_first_shutdown(world, session_id, release, calls)
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await _expired_with_the_shutdown_s_failure_told(world, session_id, "boom")


@pytest.mark.parametrize("gone", ["deleted", "renamed"])
async def test_a_closed_session_whose_agent_is_gone_is_removed_past_its_retention(
    world: SessionWorld, gone: str
) -> None:
    session_id = await world.opened_with_a_turn()
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")
    await world.released(session_id)
    if gone == "deleted":
        await agent_template_store().soft_delete(world.agent)
    else:
        await agent_template_store().rename(world.agent, f"{world.agent}-renamed")
    await moment_past(session_id, "removal_at")

    await walked(session_id)

    await world.until_removed(session_id)
