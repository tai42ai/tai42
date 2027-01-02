"""The hold on a REAL Postgres and Redis: its release, a command met as it releases, its renewal, a removed session,
a failure the kind writes as the hold ends: left on the queue for the next holder, and the hold's end settled under a
cancel during its cleanup.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, HoldEnded, RuntimeRefused, SessionRuntime
from tai42_kit.clients.impl.postgres_testing import statement_text
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tests._store_sql import a_statement_waits_on_a_lock

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.sessions import queue as queue_module
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import endings as endings_module
from tai42_skeleton.sessions.actor import engine_turns as engine_turns_module
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor import turns as turns_module
from tai42_skeleton.sessions.actor import workers as workers_module
from tai42_skeleton.sessions.actor.held import HoldEndedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.queue import pending_commands, take_hold
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.streams import _redis, commands_key, events_key

from .._fakes.hanging_call import hang_signalling
from .conftest import (
    ENGINE_ORIGIN,
    LISTENER_LOST,
    SessionWorld,
    before_the_release,
    cancelled_while_ending,
    commands_taken_by,
    engine_turn_left_by_a_lost_holder,
    fenced_writes_fail,
    hold_ended,
    holder_failures,
    later_failure_lines,
    lease_lapsed,
    lease_lost_lines,
    lease_until,
    listener_fails,
    log_lines_naming,
    moment_past,
    next_holder_executes_the_fail,
    pending_fails,
    release_outcomes,
    tai42_log_lines,
    taken_by_another_worker,
    taken_by_the_next_holder,
    the_commands_stream_breaks,
    turn_held_open,
    walked,
    worker_stop_lines,
)

pytestmark = pytest.mark.integration


async def _row_deleted(session_id: str) -> None:
    """Delete ``session_id``'s row, and with it every row of the session."""
    async with skeleton_transaction() as conn:
        await conn.execute("DELETE FROM sessions WHERE id = %s", (session_id,))


async def test_a_command_written_after_the_release_statement_is_taken_at_once_by_a_new_hold(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    release_hold = holder_module.release_hold
    sending: list[asyncio.Task[dict[str, Any]]] = []
    senders = contextvars.copy_context()

    async def a_send_after_the_release(write: writes.SessionWrite, released_id: str, token: str) -> bool:
        released = await release_hold(write, released_id, token)
        if released and not sending:
            # Sent from the release's write: the input's own write waits for the release to commit.
            sending.append(asyncio.create_task(world.send(released_id, "after release"), context=senders))
        return released

    monkeypatch.setattr(holder_module, "release_hold", a_send_after_the_release)
    await world.send(session_id, "first")

    async def sent() -> bool:
        return bool(sending)

    await poll_until(sent)
    answer = await asyncio.wait_for(sending[0], WAIT_TIMEOUT_S)
    assert answer["turn"] == 2
    await world.until_event(session_id, "turn.ended", count=2)


def _a_command_whose_fenced_write_holds_the_row_through_the_release(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, kind: str, write_it: Callable[[], Coroutine[Any, Any, Any]]
) -> tuple[list[bool], list[asyncio.Task[Any]], list[str]]:
    """The first release meets a ``kind`` command ``write_it`` writes through the fence from a task of the kind's own:
    the write holds the hold's writes lock from before the release until the release waits on it, then commits.

    What each release returned, the writing task, and the token of the hold the first release ran under.
    """
    writing: list[asyncio.Task[Any]] = []
    committing: list[asyncio.Task[None]] = []
    tokens: list[str] = []
    row_held = asyncio.Event()
    commit = asyncio.Event()
    release_waits = asyncio.Event()
    write_command = writes.SessionWrite.write_command
    write_ending_the_lease = held_module.HeldSession.write_ending_the_lease

    async def write_held_open(self: writes.SessionWrite, session_id: str, written: str, payload: Any) -> int:
        command_id = await write_command(self, session_id, written, payload)
        if written == kind and not row_held.is_set():
            row_held.set()
            await park_until(commit)
        return command_id

    async def waited_out(self: held_module.HeldSession, ends_lease: Callable[[writes.SessionWrite], Any]) -> bool:
        # Entered, the release's write waits on the hold's writes lock before its first await returns.
        release_waits.set()
        return await write_ending_the_lease(self, ends_lease)

    async def commit_once_the_release_waits() -> None:
        await park_until(release_waits)
        commit.set()

    async def the_write_holding_the_row(released_id: str) -> None:
        holder = held_here(released_id)
        assert holder is not None
        tokens.append(holder.held.token)
        writing.append(asyncio.create_task(write_it()))
        await park_until(row_held)
        committing.append(asyncio.create_task(commit_once_the_release_waits()))

    monkeypatch.setattr(writes.SessionWrite, "write_command", write_held_open)
    monkeypatch.setattr(held_module.HeldSession, "write_ending_the_lease", waited_out)
    before_the_release(monkeypatch, the_write_holding_the_row)
    return release_outcomes(monkeypatch), writing, tokens


async def test_a_kind_s_failure_whose_fenced_write_holds_the_row_as_the_release_runs_keeps_the_hold_executing_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def fail() -> None:
        await world.runtime.fail(**LISTENER_LOST)

    released, writing, tokens = _a_command_whose_fenced_write_holds_the_row_through_the_release(
        world, monkeypatch, "fail", fail
    )
    await world.send(session_id, "hi")
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == LISTENER_LOST
    await world.released(session_id)
    (write,) = writing
    assert write.exception() is None
    assert released[0] is False
    assert await commands_taken_by(session_id, "fail") == tokens
    assert await pending_fails(session_id) == []
    assert (await world.event_names(session_id)).count("session.failed") == 1


async def test_an_engine_turn_whose_fenced_write_holds_the_row_as_the_release_runs_keeps_the_hold_executing_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def open_turn() -> Any:
        return await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")

    released, writing, tokens = _a_command_whose_fenced_write_holds_the_row_through_the_release(
        world, monkeypatch, "engine_turn", open_turn
    )
    await world.send(session_id, "hi")
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}
    await world.released(session_id)
    (write,) = writing
    with pytest.raises(RuntimeRefused, match=r"^engine ended before the turn opened$"):
        await write
    assert released[0] is False
    assert await commands_taken_by(session_id, "engine_turn") == tokens


@pytest.mark.parametrize("sender", ["an input", "a close"])
async def test_a_command_written_as_the_holder_releases_is_taken_up_by_its_sender_s_take_behind_the_release(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, sender: str
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    window = asyncio.Event()
    commit = asyncio.Event()
    execute = writes.SessionWrite.execute

    async def release_held_open(self: writes.SessionWrite, sql: Any, params: Any) -> Any:
        cursor = await execute(self, sql, params)
        if sql == queue_module._RELEASE_SQL and not window.is_set():
            window.set()
            await park_until(commit)
        return cursor

    monkeypatch.setattr(writes.SessionWrite, "execute", release_held_open)
    # The sender is another worker's: it sees no holder of its own and goes to the store's take.
    monkeypatch.setattr(workers_module, "held_here", lambda _session_id: None)
    await world.send(session_id, "first")
    await asyncio.wait_for(window.wait(), timeout=WAIT_TIMEOUT_S)
    if sender == "an input":
        sending = asyncio.create_task(world.send(session_id, "as it released"))
    else:
        sending = asyncio.create_task(close_session(session_id))

    async def behind_the_release_or_sent() -> bool:
        return sending.done() or await a_statement_waits_on_a_lock()

    await poll_until(behind_the_release_or_sent)
    commit.set()
    await asyncio.wait_for(sending, timeout=WAIT_TIMEOUT_S)
    if sender == "an input":
        await world.until_event(session_id, "turn.ended", count=2)
        assert world.kind.calls.count("turn as it released") == 1
    else:
        await world.until_event(session_id, "session.closed")

    async def nothing_pending() -> bool:
        return await pending_commands(session_id) == []

    await poll_until(nothing_pending)


async def test_a_release_whose_fence_finds_the_lease_taken_releases_nothing_and_ends_the_hold_with_one_warning(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)

    async def the_lease_taken(released_id: str) -> None:
        await taken_by_another_worker(released_id)

    before_the_release(monkeypatch, the_lease_taken)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    record = await read_record(session_id)
    assert record is not None
    assert record.holder == "another-worker"


async def test_a_release_whose_fence_finds_the_record_removed_releases_nothing_and_ends_the_hold_with_one_warning(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)

    async def the_record_removed(released_id: str) -> None:
        await _row_deleted(released_id)

    before_the_release(monkeypatch, the_record_removed)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert await read_record(session_id) is None


async def test_a_release_met_by_the_hold_s_end_before_its_write_writes_nothing_and_logs_the_one_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    broken: list[RuntimeError] = []
    held_until: list[datetime | None] = []
    tokens: list[str] = []
    caplog.set_level(logging.WARNING)

    async def the_listener_fails(released_id: str) -> None:
        holder = held_here(released_id)
        assert holder is not None
        tokens.append(holder.held.token)
        failure, mended = the_commands_stream_breaks(monkeypatch)
        broken.append(failure)
        await world.until_hold_ended(holder)
        mended()
        held_until.append(await lease_until(released_id))

    before_the_release(monkeypatch, the_listener_fails)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is broken[0]
    assert holder_failures(caplog, session_id) == broken
    assert later_failure_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (tokens[0], held_until[0])


def _once_the_drain_reads_an_input(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[str], Awaitable[None]]
) -> list[Holder]:
    """Run ``act`` with the session's id once, as the first read of any holder's queue that holds an input returns;
    the holder whose drain read it."""
    read = holder_module.pending_commands
    holders: list[Holder] = []

    async def read_then_acted(read_id: str) -> list[Any]:
        commands = await read(read_id)
        if not holders and any(command.kind == "input" for command in commands):
            holder = held_here(read_id)
            assert holder is not None
            holders.append(holder)
            await act(read_id)
        return commands

    monkeypatch.setattr(holder_module, "pending_commands", read_then_acted)
    return holders


def _once_the_turn_reads_its_input(
    monkeypatch: pytest.MonkeyPatch, session_id: str, act: Callable[[str], Awaitable[None]]
) -> list[Holder]:
    """Run ``act`` with ``session_id`` once, as a turn reads its input — after the drain's act reread the record —
    before that read; the holder whose turn read it."""
    read = turns_module.read_input
    holders: list[Holder] = []

    async def read_once_acted(input_id: str) -> Any:
        if not holders:
            holder = held_here(session_id)
            assert holder is not None
            holders.append(holder)
            await act(session_id)
        return await read(input_id)

    monkeypatch.setattr(turns_module, "read_input", read_once_acted)
    return holders


async def _removed_by_another_holder(session_id: str) -> None:
    """Remove the session as another holder's remove does: its lease taken, its row and every row of it deleted."""
    await taken_by_another_worker(session_id)
    await _row_deleted(session_id)


async def _the_drain_s_holder_ended(world: SessionWorld, holders: list[Holder]) -> tuple[Holder, BaseException | None]:
    """The holder noted in ``holders``, and what its task ended with."""

    async def noted() -> bool:
        return bool(holders)

    await poll_until(noted)
    (holder,) = holders
    return holder, await hold_ended(holder.task)


async def test_a_command_read_as_another_holder_removes_the_session_ends_the_hold_with_one_warning_and_no_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    holders = _once_the_drain_reads_an_input(monkeypatch, _removed_by_another_holder)
    sending = asyncio.create_task(world.send(session_id, "hi"))
    holder, failure = await _the_drain_s_holder_ended(world, holders)
    assert failure is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert holder.held.sandbox is None
    assert "turn hi" not in world.kind.calls
    assert await read_record(session_id) is None
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def test_a_command_whose_record_read_raises_ends_the_hold_on_that_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    gone = ConnectionError("database gone")
    read_record_of = held_module.read_record

    async def the_record_read_raises(read_id: str) -> None:
        async def raising_once(record_id: str) -> Any:
            monkeypatch.setattr(held_module, "read_record", read_record_of)
            raise gone

        monkeypatch.setattr(held_module, "read_record", raising_once)

    holders = _once_the_drain_reads_an_input(monkeypatch, the_record_read_raises)
    sending = asyncio.create_task(world.send(session_id, "hi"))
    _, failure = await _the_drain_s_holder_ended(world, holders)
    assert failure is gone
    assert holder_failures(caplog, session_id) == [gone]
    assert lease_lost_lines(caplog) == []
    assert "turn hi" not in world.kind.calls
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def test_an_input_read_as_another_holder_removes_the_session_ends_the_hold_with_one_warning_and_no_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    holders = _once_the_turn_reads_its_input(monkeypatch, session_id, _removed_by_another_holder)
    sending = asyncio.create_task(world.send(session_id, "hi"))
    _, failure = await _the_drain_s_holder_ended(world, holders)
    assert failure is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert "turn hi" not in world.kind.calls
    assert await read_record(session_id) is None
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def test_a_take_over_that_finds_the_session_removed_at_its_open_turn_s_command_ends_with_one_warning(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await engine_turn_left_by_a_lost_holder(world)
    caplog.set_level(logging.WARNING)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "idle"

    world.kind.attach = attach
    read = engine_turns_module.pending_engine_turns
    reads: list[str] = []

    async def removed_at_the_open_turn_s_command_read(read_id: str) -> list[Any]:
        """The take-over's read of the engine turns' queue is its hold's read of the open turn's command."""
        reads.append(read_id)
        await _removed_by_another_holder(read_id)
        return await read(read_id)

    monkeypatch.setattr(engine_turns_module, "pending_engine_turns", removed_at_the_open_turn_s_command_read)
    holder = await hold_and_serve(session_id)
    assert holder is not None
    failure = await hold_ended(holder.task)
    assert len(reads) == 1
    assert failure is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert await read_record(session_id) is None


async def test_a_failure_met_once_another_holder_took_the_lease_ends_the_hold_with_one_warning_and_no_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    broken = RuntimeError("the input's read failed")

    async def taken_by_another_then_the_read_fails(taken_id: str) -> None:
        await taken_by_another_worker(taken_id)
        raise broken

    holders = _once_the_turn_reads_its_input(monkeypatch, session_id, taken_by_another_then_the_read_fails)
    sending = asyncio.create_task(world.send(session_id, "hi"))
    _, failure = await _the_drain_s_holder_ended(world, holders)
    assert failure is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert "turn hi" not in world.kind.calls
    record = await read_record(session_id)
    assert record is not None
    assert record.holder == "another-worker"
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


def _removed_then_the_record_s_second_read(
    monkeypatch: pytest.MonkeyPatch, second_read: Callable[[], Awaitable[None]]
) -> Callable[[str], Awaitable[None]]:
    """An act that removes the session as another holder does, then runs ``second_read`` before the second record read
    from then on: the drain's act's reread is the first, the hold's end's read of its lease the second."""
    read_record_of = held_module.read_record

    async def removed(session_id: str) -> None:
        await _removed_by_another_holder(session_id)
        reads: list[str] = []

        async def second_read_staged(record_id: str) -> Any:
            reads.append(record_id)
            if len(reads) == 2:
                await second_read()
            return await read_record_of(record_id)

        monkeypatch.setattr(held_module, "read_record", second_read_staged)

    return removed


async def test_a_hold_s_end_whose_lease_read_raises_raises_its_failure_and_logs_the_read_s_beside_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    gone = ConnectionError("database gone")

    async def raises() -> None:
        raise gone

    holders = _once_the_drain_reads_an_input(monkeypatch, _removed_then_the_record_s_second_read(monkeypatch, raises))
    sending = asyncio.create_task(world.send(session_id, "hi"))
    _, failure = await _the_drain_s_holder_ended(world, holders)
    assert isinstance(failure, LookupError)
    assert str(failure) == f"session {session_id} does not exist"
    assert holder_failures(caplog, session_id) == [failure]
    later = later_failure_lines(caplog)
    assert later == [f"session {session_id}: the hold already ended on {failure!r}; a later failure: {gone!r}"]
    assert lease_lost_lines(caplog) == []
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def test_a_hold_cancelled_while_its_end_reads_its_lease_logs_its_failure_and_settles_its_end(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    reading = asyncio.Event()
    hangs = _signalling_then_hanging(reading)
    holders = _once_the_drain_reads_an_input(monkeypatch, _removed_then_the_record_s_second_read(monkeypatch, hangs))
    sending = asyncio.create_task(world.send(session_id, "hi"))
    await asyncio.wait_for(reading.wait(), WAIT_TIMEOUT_S)
    (holder,) = holders
    task = holder.task
    assert not task.done()
    await stop_holders()
    assert task.cancelled()
    (logged,) = cancelled_while_ending(caplog, session_id)
    assert logged.levelno == logging.ERROR
    assert logged.exc_info is not None
    assert isinstance(logged.exc_info[1], LookupError)
    assert str(logged.exc_info[1]) == f"session {session_id} does not exist"
    assert holder.held.hold.ended
    assert lease_lost_lines(caplog) == []
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def test_a_failure_after_this_holder_released_its_lease_is_raised_with_no_read_of_the_lease(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    late = RuntimeError("a failure after the release")
    run_lease_ending_write = Holder.run_lease_ending_write
    holders: list[Holder] = []

    async def failing_once_the_lease_ended(
        holder: Holder, ends_lease: Callable[[writes.SessionWrite], Awaitable[bool]]
    ) -> bool:
        ended = await run_lease_ending_write(holder, ends_lease)
        if ended and not holders:
            holders.append(holder)
            holder.held.end_hold_on(late)
        return ended

    monkeypatch.setattr(Holder, "run_lease_ending_write", failing_once_the_lease_ended)
    await world.send(session_id, "hi")
    _, failure = await _the_drain_s_holder_ended(world, holders)
    assert failure is late
    assert holder_failures(caplog, session_id) == [late]
    assert lease_lost_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None


def _first_write_held_past_its_commit(
    monkeypatch: pytest.MonkeyPatch, held_until: Callable[[], Awaitable[object]], landed: Callable[[], int]
) -> None:
    """Hold the first fenced write in which ``landed``'s count grew past its commit until ``held_until`` returns, before
    it returns."""
    fenced_write = held_module.fenced_write
    held: list[writes.SessionWrite] = []

    @asynccontextmanager
    async def held_once_committed(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        before = landed()
        async with fenced_write(token, fence_ids) as write:
            yield write
        if landed() > before and not held:
            held.append(write)
            await held_until()

    monkeypatch.setattr(held_module, "fenced_write", held_once_committed)


def _release_held_past_its_commit(
    monkeypatch: pytest.MonkeyPatch, held_until: Callable[[], Awaitable[object]]
) -> list[bool]:
    """Hold the first release's fenced write past its commit until ``held_until`` returns, before the release returns;
    what each release returned."""
    outcomes = release_outcomes(monkeypatch)
    _first_write_held_past_its_commit(monkeypatch, held_until, lambda: len(outcomes))
    return outcomes


def _record_deletes(monkeypatch: pytest.MonkeyPatch, landed: list[str] | None = None) -> list[str]:
    """Each session whose record a write deleted, in order, noted in ``landed`` too as ``delete`` where it is given."""
    execute = writes.SessionWrite.execute
    deleted: list[str] = []

    async def noted(write: writes.SessionWrite, sql: Any, params: Any) -> Any:
        answer = await execute(write, sql, params)
        if statement_text(sql).startswith("DELETE FROM sessions "):
            deleted.append(params[0])
            if landed is not None:
                landed.append("delete")
        return answer

    monkeypatch.setattr(writes.SessionWrite, "execute", noted)
    return deleted


async def test_a_renewal_due_as_the_hold_releases_cleanly_waits_the_release_out_and_logs_no_lost_lease(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    # A renewal is due every third of the lease: one comes due while the release is held.
    outcomes = _release_held_past_its_commit(monkeypatch, lambda: asyncio.sleep(0.7))
    caplog.set_level(logging.INFO)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert outcomes[:1] == [True]
    assert lease_lost_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None


@pytest.mark.parametrize("written", ["engine_turn", "fail"], ids=["an engine turn", "a kind's failure"])
async def test_a_kind_s_write_begun_as_the_hold_releases_is_refused_as_the_hold_ended_and_writes_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, written: str
) -> None:
    session_id = await world.opened()
    await world.released(session_id)

    async def a_write_waits_on_the_hold() -> None:
        holder = held_here(session_id)
        assert holder is not None
        lock = holder.held.hold._writes

        async def waiting() -> bool:
            return bool(lock._waiters)

        await poll_until(waiting)

    outcomes = _release_held_past_its_commit(monkeypatch, a_write_waits_on_the_hold)
    caplog.set_level(logging.INFO)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]

    async def releasing() -> bool:
        return bool(outcomes)

    await poll_until(releasing)
    writing = (
        world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
        if written == "engine_turn"
        else world.runtime.fail(**LISTENER_LOST)
    )
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await writing
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert await hold_ended(task) is None
    assert outcomes[:1] == [True]
    assert await commands_taken_by(session_id, written) == []
    assert lease_lost_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None


def _runs_the_renewal(task: asyncio.Task[Any] | None) -> bool:
    coro = None if task is None else task.get_coro()
    return coro is not None and coro.__qualname__ == "Holder._renew"


def _in_a_renewal() -> bool:
    return _runs_the_renewal(asyncio.current_task())


def _renewal_task() -> asyncio.Task[Any]:
    (renewal,) = [task for task in asyncio.all_tasks() if _runs_the_renewal(task)]
    return renewal


def _lease_writes_noted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each lease write of any hold as it lands, in order: ``renewal`` at a renewal's commit, ``release <outcome>`` at a
    release's statement."""
    fenced_write = held_module.fenced_write
    release = holder_module.release_hold
    landed: list[str] = []

    @asynccontextmanager
    async def noted_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        async with fenced_write(token, fence_ids) as write:
            yield write
        if _in_a_renewal():
            landed.append("renewal")

    async def noted_release(write: writes.SessionWrite, session_id: str, token: str) -> bool:
        released = await release(write, session_id, token)
        landed.append(f"release {released}")
        return released

    monkeypatch.setattr(held_module, "fenced_write", noted_write)
    monkeypatch.setattr(holder_module, "release_hold", noted_release)
    return landed


def _renewal_held_open_once_armed(monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[None]]:
    """Hold the first renewal's fenced write open inside its write once armed; the call that arms it, returns once that
    renewal is held, and lets it go 0.3 s later."""
    fenced_write = held_module.fenced_write
    renewing, let_go = asyncio.Event(), asyncio.Event()
    armed: list[bool] = []

    @asynccontextmanager
    async def a_renewal_held_open(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        async with fenced_write(token, fence_ids) as write:
            yield write
            if armed and _in_a_renewal() and not renewing.is_set():
                renewing.set()
                await park_until(let_go)

    async def a_renewal_in_flight() -> None:
        armed.append(True)
        await park_until(renewing)
        asyncio.get_running_loop().call_later(0.3, let_go.set)

    monkeypatch.setattr(held_module, "fenced_write", a_renewal_held_open)
    return a_renewal_in_flight


def _release_held_open(monkeypatch: pytest.MonkeyPatch, held_open: Callable[[], Awaitable[None]]) -> list[datetime]:
    """Have the first release, its statement run, await ``held_open`` inside its open write; the lease's end as the
    store held it before that write."""
    release = holder_module.release_hold
    before: list[datetime] = []

    async def release_held(write: writes.SessionWrite, session_id: str, token: str) -> bool:
        if before:
            return await release(write, session_id, token)
        until = await lease_until(session_id)
        assert until is not None
        before.append(until)
        released = await release(write, session_id, token)
        await held_open()
        return released

    monkeypatch.setattr(holder_module, "release_hold", release_held)
    return before


async def _forever() -> None:
    await asyncio.Event().wait()


def _signalling_then_hanging(signal: asyncio.Event) -> Callable[[], Awaitable[None]]:
    """A call that sets ``signal`` as it is entered, then never returns."""

    async def hangs() -> None:
        signal.set()
        await _forever()

    return hangs


async def test_a_release_due_while_a_renewal_writes_waits_it_out_and_releases_after_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    landed = _lease_writes_noted(monkeypatch)
    a_renewal_in_flight = _renewal_held_open_once_armed(monkeypatch)

    async def a_renewal_in_flight_at_the_release(released_id: str) -> None:
        await a_renewal_in_flight()

    before_the_release(monkeypatch, a_renewal_in_flight_at_the_release)
    caplog.set_level(logging.INFO)
    await world.send(session_id, "hi")
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert landed[-2:] == ["renewal", "release True"]
    assert lease_lost_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None


async def test_a_renewal_waiting_on_a_release_ended_past_the_bound_is_cancelled_and_writes_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    landed = _lease_writes_noted(monkeypatch)
    renewals: list[asyncio.Task[Any]] = []
    queued = asyncio.Event()

    async def a_renewal_queued_behind() -> None:
        renewals.append(_renewal_task())
        # A renewal is due every third of the lease: one comes due while the release is held.
        await asyncio.sleep(0.7)
        queued.set()
        await _forever()

    before = _release_held_open(monkeypatch, a_renewal_queued_behind)
    caplog.set_level(logging.WARNING)
    await world.send(session_id, "hi")
    holder, task = _HOLDERS[session_id]
    await asyncio.wait_for(queued.wait(), WAIT_TIMEOUT_S)
    since = len(landed)
    await stop_holders()
    assert task.cancelled()
    (renewal,) = renewals
    assert renewal.cancelled()
    assert landed[since:] == []
    assert lease_lost_lines(caplog) == []
    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (holder.held.token, before[0])


async def test_a_renewal_queued_behind_a_release_that_keeps_the_hold_renews(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    landed = _lease_writes_noted(monkeypatch)

    async def a_renewal_queued_behind() -> None:
        # A renewal is due every third of the lease: one comes due while the release is held.
        await asyncio.sleep(0.7)

    async def a_fail_written(released_id: str) -> None:
        await listener_fails(world)

    _release_held_open(monkeypatch, a_renewal_queued_behind)
    before_the_release(monkeypatch, a_fail_written)
    caplog.set_level(logging.WARNING)
    await world.send(session_id, "hi")

    async def renewed_after_the_kept_release() -> bool:
        return "release False" in landed and "renewal" in landed[landed.index("release False") :]

    await poll_until(renewed_after_the_kept_release)
    assert [written for written in landed if written.startswith("release")][:1] == ["release False"]
    assert lease_lost_lines(caplog) == []
    await world.until_event(session_id, "session.failed")


async def test_a_release_whose_statement_raises_in_its_write_writes_none_of_it_and_ends_the_hold_on_the_raise(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    gone = ConnectionError("database gone")

    async def the_write_fails() -> None:
        raise gone

    before = _release_held_open(monkeypatch, the_write_fails)
    await world.send(session_id, "hi")
    holder, task = _HOLDERS[session_id]
    assert await hold_ended(task) is gone
    assert holder_failures(caplog, session_id) == [gone]
    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (holder.held.token, before[0])
    await lease_lapsed(session_id)
    assert (await world.send(session_id, "after the lapse"))["turn"] == 2
    record = await read_record(session_id)
    assert record is not None
    assert record.holder != holder.held.token


async def test_a_release_ended_past_the_bound_in_its_write_writes_none_of_it_and_logs_no_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    held_open = asyncio.Event()
    before = _release_held_open(monkeypatch, _signalling_then_hanging(held_open))
    caplog.set_level(logging.INFO)
    await world.send(session_id, "hi")
    holder, task = _HOLDERS[session_id]
    await asyncio.wait_for(held_open.wait(), WAIT_TIMEOUT_S)
    await stop_holders()
    assert task.cancelled()
    assert cancelled_while_ending(caplog, session_id) == []
    assert holder_failures(caplog, session_id) == []
    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (holder.held.token, before[0])
    await lease_lapsed(session_id)
    assert (await world.send(session_id, "after the lapse"))["turn"] == 2


def _kind_missing_lines(caplog: pytest.LogCaptureFixture, kind: str) -> list[tuple[int, str]]:
    """The lines telling ``kind`` missing on this worker."""
    return log_lines_naming(caplog, f"kind {kind} is not installed on this worker")


async def test_a_sender_on_a_worker_without_the_session_s_kind_answers_queued_and_tells_the_kind_missing_once(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(workers_module, "_kinds_told_missing", set())
    session_id = await world.opened()
    await world.released(session_id)
    caplog.set_level(logging.WARNING)
    installed = workers_module.installed_kind
    monkeypatch.setattr(workers_module, "installed_kind", lambda kind: None)
    assert (await world.send(session_id, "served elsewhere"))["turn"] is None
    assert (await world.event_names(session_id)).count("input.queued") == 1
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None
    told = (
        logging.WARNING,
        f"session {session_id}: kind {world.kind.name} is not installed on this worker; "
        "the commands of its sessions wait for a worker that serves it",
    )
    assert _kind_missing_lines(caplog, world.kind.name) == [told]
    assert (await world.send(session_id, "and again"))["turn"] is None
    await walked(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert record.holder is None
    assert _kind_missing_lines(caplog, world.kind.name) == [told]
    monkeypatch.setattr(workers_module, "installed_kind", installed)
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended", count=2)
    assert await world.final_texts(session_id) == ["echo: served elsewhere", "echo: and again"]


async def test_a_sender_without_the_kind_answers_queued_for_a_session_a_worker_with_it_holds_and_runs_the_input(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workers_module, "_kinds_told_missing", set())
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    assert (await world.send(session_id, "first"))["turn"] == 1
    await world.until_event(session_id, "turn.started")
    # The second sender is another worker's, without the kind: it sees no holder of its own.
    monkeypatch.setattr(workers_module, "held_here", lambda _session_id: None)
    monkeypatch.setattr(workers_module, "installed_kind", lambda kind: None)
    assert (await world.send(session_id, "second"))["turn"] is None
    assert (await world.event_names(session_id)).count("input.queued") == 1
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended", count=2)
    assert await world.final_texts(session_id) == ["echo: first", "echo: second"]


async def test_a_take_takes_a_session_nobody_holds_or_whose_lease_lapsed_and_no_other(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    assert await take_hold(session_id, "taker-one") is True
    assert await take_hold(session_id, "taker-two") is False
    await lease_lapsed(session_id)
    assert await take_hold(session_id, "taker-two") is True
    assert await take_hold("no-such-session", "taker-three") is False
    record = await read_record(session_id)
    assert record is not None
    assert record.holder == "taker-two"


async def test_a_renewal_that_fails_ends_the_hold_as_the_holder_s_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened()
    await world.turn_held(session_id, "long")
    task = _HOLDERS[session_id][1]
    fenced_writes_fail(monkeypatch, ConnectionError("database gone"))
    caplog.set_level(logging.ERROR)
    assert isinstance(await hold_ended(task), ConnectionError)
    (failed,) = [record for record in caplog.records if "its holder failed" in record.getMessage()]
    assert failed.exc_info is not None
    assert isinstance(failed.exc_info[1], ConnectionError)


async def test_a_hold_that_ended_on_its_renewal_s_failure_refuses_every_later_write_and_renews_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened(keep_running=True)
    holder, task = _HOLDERS[session_id]
    fenced_write = held_module.fenced_write
    renewals: list[str] = []

    @asynccontextmanager
    async def failing_first(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        renewals.append(token)
        if len(renewals) == 1:
            raise ConnectionError("database gone")
        async with fenced_write(token, fence_ids) as write:
            yield write

    monkeypatch.setattr(held_module, "fenced_write", failing_first)
    assert isinstance(await hold_ended(task), ConnectionError)
    held_until = await lease_until(session_id)
    with pytest.raises(HoldEndedError):
        async with holder.held.fenced():
            pass
    assert renewals == [holder.held.token]
    assert await lease_until(session_id) == held_until


async def test_a_renewal_that_finds_the_lease_taken_ends_the_hold_with_one_warning_and_no_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await world.opened(keep_running=True)
    task = _HOLDERS[session_id][1]
    caplog.set_level(logging.WARNING)
    await taken_by_another_worker(session_id)
    assert await hold_ended(task) is None
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]


async def test_a_hold_whose_lease_was_taken_writes_one_line_though_its_open_engine_turn_s_end_is_refused(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id, turn = await world.opened_with_an_engine_turn()
    task = _HOLDERS[session_id][1]
    caplog.set_level(logging.WARNING)
    await taken_by_another_worker(session_id)
    assert await hold_ended(task) is None
    with pytest.raises(HoldEnded) as refused:
        await turn.end()
    assert isinstance(refused.value.__cause__, HoldEndedError)
    lines = tai42_log_lines(caplog)
    assert lines == [(logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")]


async def test_a_hold_stopped_while_its_drain_reads_the_queue_executes_no_further_command(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    holder, task = _HOLDERS[session_id]
    stopping = RuntimeError("the hold's work failed")
    read = holder_module.pending_commands

    async def stopped_during_the_read(read_id: str) -> list[Any]:
        commands = await read(read_id)
        if any(command.kind == "input" for command in commands):
            holder.held.end_hold_on(stopping)
        return commands

    monkeypatch.setattr(holder_module, "pending_commands", stopped_during_the_read)
    sending = asyncio.create_task(world.send(session_id, "after the stop"))
    assert await hold_ended(task) is stopping
    assert "turn after the stop" not in world.kind.calls
    assert "turn.started" not in await world.event_names(session_id)
    sending.cancel()
    await asyncio.gather(sending, return_exceptions=True)


async def _expired_and_due_for_removal(world: SessionWorld) -> str:
    """A session expired, released and past its ``removal_at``: its id, the walk's remove still to come."""
    session_id = await world.opened()
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    return session_id


async def _streams_left(session_id: str) -> int:
    async with _redis() as redis:
        return await redis.exists(events_key(session_id), commands_key(session_id))


async def _removed_clean(session_id: str) -> None:
    """The walk's remove ran to its end: the holder's task ended clean, the record and both streams gone."""
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert await read_record(session_id) is None
    assert held_here(session_id) is None
    assert await _streams_left(session_id) == 0


async def test_a_remove_deletes_the_session_s_streams_and_ends_its_hold(world: SessionWorld) -> None:
    session_id = await _expired_and_due_for_removal(world)
    await walked(session_id)
    await _removed_clean(session_id)


async def test_a_renewal_due_as_the_remove_deletes_the_record_waits_it_out_and_logs_no_lost_lease(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await _expired_and_due_for_removal(world)
    deleted = _record_deletes(monkeypatch)
    # A renewal is due every third of the lease: one comes due while the remove's delete is held.
    _first_write_held_past_its_commit(monkeypatch, lambda: asyncio.sleep(0.7), lambda: len(deleted))
    caplog.set_level(logging.INFO)
    await walked(session_id)
    await _removed_clean(session_id)
    assert deleted == [session_id]
    assert lease_lost_lines(caplog) == []


async def test_a_remove_due_while_a_renewal_writes_waits_it_out_and_deletes_the_record_after_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await _expired_and_due_for_removal(world)
    landed = _lease_writes_noted(monkeypatch)
    _record_deletes(monkeypatch, landed)
    inputs_with_attachments = endings_module.inputs_with_attachments
    a_renewal_in_flight = _renewal_held_open_once_armed(monkeypatch)

    async def read_with_a_renewal_in_flight(removed_id: str) -> list[tuple[str, list[str]]]:
        await a_renewal_in_flight()
        return await inputs_with_attachments(removed_id)

    monkeypatch.setattr(endings_module, "inputs_with_attachments", read_with_a_renewal_in_flight)
    caplog.set_level(logging.INFO)
    await walked(session_id)
    await _removed_clean(session_id)
    assert landed[-2:] == ["renewal", "delete"]
    assert lease_lost_lines(caplog) == []


async def test_a_remove_whose_delete_raises_in_its_write_keeps_the_record_for_the_next_remove(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _expired_and_due_for_removal(world)
    execute = writes.SessionWrite.execute
    gone = ConnectionError("database gone")
    before: list[datetime | None] = []

    async def the_delete_fails(write: writes.SessionWrite, sql: Any, params: Any) -> Any:
        if statement_text(sql).startswith("DELETE FROM sessions ") and not before:
            before.append(await lease_until(session_id))
            raise gone
        return await execute(write, sql, params)

    monkeypatch.setattr(writes.SessionWrite, "execute", the_delete_fails)
    await walked(session_id)
    holder, task = _HOLDERS[session_id]
    assert await hold_ended(task) is gone
    assert holder_failures(caplog, session_id) == [gone]
    record = await read_record(session_id)
    assert record is not None
    assert (record.holder, record.lease_until) == (holder.held.token, before[0])
    assert await _streams_left(session_id) == 0
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


def _first_streams_delete(monkeypatch: pytest.MonkeyPatch, first: Callable[[], Awaitable[None]]) -> None:
    """Have the holders' first delete of a session's streams run ``first`` instead; every later one deletes them."""
    delete = endings_module.delete_session_streams
    asked: list[str] = []

    async def deleted_after_the_first(session_id: str) -> None:
        asked.append(session_id)
        if len(asked) == 1:
            await first()
            return
        await delete(session_id)

    monkeypatch.setattr(endings_module, "delete_session_streams", deleted_after_the_first)


async def test_a_remove_whose_streams_delete_raises_keeps_the_record_and_its_remove_for_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _expired_and_due_for_removal(world)
    gone = ConnectionError("redis gone")

    async def the_delete_fails() -> None:
        raise gone

    _first_streams_delete(monkeypatch, the_delete_fails)
    await walked(session_id)
    holder, task = _HOLDERS[session_id]
    assert await hold_ended(task) is gone
    assert holder_failures(caplog, session_id) == [gone]
    assert await read_record(session_id) is not None
    assert [(command.kind, command.taken_by) for command in await pending_commands(session_id)] == [
        ("remove", holder.held.token)
    ]
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


async def test_a_remove_ended_past_the_stop_s_bound_at_its_streams_delete_keeps_the_record_for_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id = await _expired_and_due_for_removal(world)
    deleting = asyncio.Event()
    _first_streams_delete(monkeypatch, _signalling_then_hanging(deleting))
    caplog.set_level(logging.INFO)
    await walked(session_id)
    task = _HOLDERS[session_id][1]
    await asyncio.wait_for(deleting.wait(), WAIT_TIMEOUT_S)
    await stop_holders()
    assert task.cancelled()
    assert holder_failures(caplog, session_id) == []
    assert cancelled_while_ending(caplog, session_id) == []
    assert await read_record(session_id) is not None
    assert await _streams_left(session_id) == 2
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


def _first_remove_meets(monkeypatch: pytest.MonkeyPatch, act: Callable[[Holder], Awaitable[None]]) -> list[str]:
    """Run ``act`` with the holder once, as the first remove reads its inputs' media, after its compute acts; the
    token of that holder."""
    inputs_with_attachments = endings_module.inputs_with_attachments
    tokens: list[str] = []

    async def acted_first(removed_id: str) -> list[tuple[str, list[str]]]:
        if not tokens:
            holder = held_here(removed_id)
            assert holder is not None
            tokens.append(holder.held.token)
            await act(holder)
        return await inputs_with_attachments(removed_id)

    monkeypatch.setattr(endings_module, "inputs_with_attachments", acted_first)
    return tokens


async def test_a_remove_whose_hold_ended_on_a_child_s_failure_keeps_the_streams_and_the_record_for_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _expired_and_due_for_removal(world)
    broken: list[RuntimeError] = []

    async def the_listener_fails(holder: Holder) -> None:
        failure, mended = the_commands_stream_breaks(monkeypatch)
        broken.append(failure)
        await world.until_hold_ended(holder)
        mended()

    tokens = _first_remove_meets(monkeypatch, the_listener_fails)
    await walked(session_id)
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is broken[0]
    assert holder_failures(caplog, session_id) == broken
    assert await _streams_left(session_id) == 2
    assert await read_record(session_id) is not None
    assert [(command.kind, command.taken_by) for command in await pending_commands(session_id)] == [
        ("remove", tokens[0])
    ]
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


async def test_a_remove_whose_lease_was_taken_before_its_streams_delete_keeps_the_new_holder_s_streams(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id = await _expired_and_due_for_removal(world)
    caplog.set_level(logging.WARNING)

    async def the_lease_taken(holder: Holder) -> None:
        await taken_by_another_worker(holder.held.session_id)
        await world.until_hold_ended(holder)

    _first_remove_meets(monkeypatch, the_lease_taken)
    await walked(session_id)
    task = _HOLDERS[session_id][1]
    assert await hold_ended(task) is None
    assert holder_failures(caplog, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    assert await _streams_left(session_id) == 2
    record = await read_record(session_id)
    assert record is not None
    assert record.holder == "another-worker"


async def test_a_closed_session_s_release_whose_streams_delete_raises_keeps_the_record_for_its_remove(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    gone = ConnectionError("redis gone")
    releasing: list[tuple[str, asyncio.Task[Any]]] = []

    async def the_delete_fails() -> None:
        holder = held_here(session_id)
        task = asyncio.current_task()
        assert holder is not None
        assert task is not None
        releasing.append((holder.held.token, task))
        raise gone

    _first_streams_delete(monkeypatch, the_delete_fails)
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")

    async def delete_tried() -> bool:
        return bool(releasing)

    await poll_until(delete_tried)
    ((token, task),) = releasing
    assert await hold_ended(task) is gone
    assert holder_failures(caplog, session_id) == [gone]
    record = await read_record(session_id)
    assert record is not None
    assert (record.state, record.holder) == ("closed", token)
    await moment_past(session_id, "removal_at")
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


async def test_a_closed_session_s_release_ended_past_the_stop_s_bound_at_its_streams_delete_keeps_the_record(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id = await world.opened()
    await world.released(session_id)
    releasing: list[tuple[str, asyncio.Task[Any]]] = []

    async def the_delete_hangs() -> None:
        holder = held_here(session_id)
        task = asyncio.current_task()
        assert holder is not None
        assert task is not None
        releasing.append((holder.held.token, task))
        await asyncio.Event().wait()

    _first_streams_delete(monkeypatch, the_delete_hangs)
    caplog.set_level(logging.INFO)
    await close_session(session_id)
    await world.until_event(session_id, "session.closed")

    async def delete_hanging() -> bool:
        return bool(releasing)

    await poll_until(delete_hanging)
    ((token, task),) = releasing
    await stop_holders()
    assert task.cancelled()
    assert holder_failures(caplog, session_id) == []
    assert cancelled_while_ending(caplog, session_id) == []
    record = await read_record(session_id)
    assert record is not None
    assert (record.state, record.holder) == ("closed", token)
    assert await _streams_left(session_id) == 2
    await moment_past(session_id, "removal_at")
    await lease_lapsed(session_id)
    await walked(session_id)
    await _removed_clean(session_id)


async def _executed_by_the_next_holder(world: SessionWorld, session_id: str) -> None:
    """The kind's ``fail`` left pending on the queue, unexecuted; with its turn let go, the next holder executes it."""
    world.kind.hold_turn.set()
    await next_holder_executes_the_fail(world, session_id)


def _a_kind_s_failure_written_in_the_release(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, *, release_fails: Exception | None
) -> tuple[list[asyncio.Task[None]], list[asyncio.Task[None]], asyncio.Event]:
    """The first release has the kind's ``fail`` written from a task of the kind's own, then the release raises
    ``release_fails`` or waits for good; the holder's task, the ``fail`` task, and the event set once it is written.
    Every later release runs as it is.
    """
    holders: list[asyncio.Task[None]] = []
    failing: list[asyncio.Task[None]] = []
    in_flight = asyncio.Event()

    async def a_fail_then_the_release_s_end(released_id: str) -> None:
        holders.append(_HOLDERS[released_id][1])
        failing.append(asyncio.create_task(world.runtime.fail(**LISTENER_LOST)))
        await poll_until(lambda: all(task.done() for task in failing))
        in_flight.set()
        if release_fails is not None:
            raise release_fails
        await asyncio.Event().wait()
        raise AssertionError("the release was never answered")

    before_the_release(monkeypatch, a_fail_then_the_release_s_end)
    return holders, failing, in_flight


async def test_a_kind_s_failure_written_while_the_release_fails_is_left_to_the_next_holder_as_the_hold_ends_on_it(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    gone = ConnectionError("database gone")
    holders, failing, in_flight = _a_kind_s_failure_written_in_the_release(world, monkeypatch, release_fails=gone)
    await world.send(session_id, "hi")
    await asyncio.wait_for(in_flight.wait(), WAIT_TIMEOUT_S)
    (task,), (fail,) = holders, failing
    assert await hold_ended(task) is gone
    assert fail.exception() is None
    await _executed_by_the_next_holder(world, session_id)


async def test_a_kind_s_failure_written_while_a_release_hangs_survives_the_stop_that_ends_its_task_past_the_bound(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    await world.released(session_id)
    holders, failing, in_flight = _a_kind_s_failure_written_in_the_release(world, monkeypatch, release_fails=None)
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    caplog.set_level(logging.INFO)
    await world.send(session_id, "hi")
    await asyncio.wait_for(in_flight.wait(), WAIT_TIMEOUT_S)
    (task,), (fail,) = holders, failing
    await stop_holders()
    assert task.cancelled()
    assert fail.exception() is None
    assert worker_stop_lines(caplog, session_id) == [
        (
            logging.WARNING,
            f"session {session_id}: its holder still held past TAI_SESSIONS_STOP_SECONDS (0.5); its task is ended",
        )
    ]
    await _executed_by_the_next_holder(world, session_id)


async def _a_kind_s_failure_written_while_a_turn_runs(
    world: SessionWorld, *, keep_running: bool = False
) -> tuple[str, Holder, asyncio.Task[None]]:
    """A turn held running and the kind's failure written under it, its ``fail`` returned: unexecuted while the turn
    runs; the hold's task. ``keep_running`` keeps the opening hold, so the turn runs on it."""
    session_id, holder, task = await turn_held_open(world, "long", keep_running=keep_running)
    await listener_fails(world)
    return session_id, holder, task


def _read_failing_once_a_fail_is_pending(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    """The holder's first read of its queue that holds a ``fail`` raises ``failure``; every other read runs as it is."""
    read = holder_module.pending_commands
    raised: list[Exception] = []

    async def read_failing_once_written(read_id: str) -> list[Any]:
        commands = await read(read_id)
        if not raised and any(command.kind == "fail" for command in commands):
            raised.append(failure)
            raise failure
        return commands

    monkeypatch.setattr(holder_module, "pending_commands", read_failing_once_written)


@pytest.mark.parametrize("where", ["the drain", "its except"])
async def test_a_kind_s_failure_pending_where_the_hold_ends_on_a_raise_is_left_to_the_next_holder(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    drained = RuntimeError("the queue's read failed")
    raised = {"the drain": drained, "its except": RuntimeError("the exec handle's drop failed")}[where]

    drop = holder_module.drop_exec_handle
    dropped: list[Exception] = []

    def raising_once(*args: Any) -> None:
        if dropped:
            return drop(*args)
        dropped.append(raised)
        raise raised

    _read_failing_once_a_fail_is_pending(monkeypatch, drained)
    if where == "its except":
        monkeypatch.setattr(holder_module, "drop_exec_handle", raising_once)
    session_id, _, task = await _a_kind_s_failure_written_while_a_turn_runs(world)
    assert await hold_ended(task) is raised
    await _executed_by_the_next_holder(world, session_id)


async def test_a_stop_while_a_turn_runs_ends_the_hold_within_the_bound_and_leaves_its_pending_failure(
    world: SessionWorld, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    session_id, holder, task = await _a_kind_s_failure_written_while_a_turn_runs(world)
    turn = holder.held.turn
    assert turn is not None
    assert turn.task is not None
    await stop_holders()
    assert not task.cancelled()
    assert task.exception() is None
    assert turn.task.cancelled()
    assert worker_stop_lines(caplog, session_id) == [
        (logging.INFO, f"session {session_id}: its worker stops; the hold ends and its lease lapses")
    ]
    await _executed_by_the_next_holder(world, session_id)


async def test_a_kind_s_failure_pending_where_the_lease_is_lost_stays_on_the_queue_beside_the_lease_s_line(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    caplog.set_level(logging.WARNING)
    session_id, _, task = await _a_kind_s_failure_written_while_a_turn_runs(world)
    await taken_by_another_worker(session_id)
    assert await hold_ended(task) is None
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    await _executed_by_the_next_holder(world, session_id)


async def test_a_kind_s_failure_whose_write_a_cancel_interrupts_after_its_commit_is_done_with_its_one_failure(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    after_commit = writes._after_commit
    publishing = asyncio.Event()

    async def held_at_the_failure_s_publish(write: writes.SessionWrite) -> None:
        if any(event.event == "session.failed" for event in write.logged):
            publishing.set()
            await asyncio.Event().wait()
        await after_commit(write)

    monkeypatch.setattr(writes, "_after_commit", held_at_the_failure_s_publish)
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id, _, task = await _a_kind_s_failure_written_while_a_turn_runs(world)
    world.kind.hold_turn.set()
    await asyncio.wait_for(publishing.wait(), WAIT_TIMEOUT_S)
    await stop_holders()
    assert task.cancelled()
    assert (await world.event_names(session_id)).count("session.failed") == 1
    assert await pending_fails(session_id) == []


def _listener_slow_to_take_its_cancel(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """The first holder listener cancelled at its read holds the cancel until cancelled again; the event set then."""
    read = holder_module.read_stream
    holding = asyncio.Event()

    async def read_slow_to_cancel(*args: Any) -> Any:
        try:
            return await read(*args)
        except asyncio.CancelledError:
            if holding.is_set():
                raise
            holding.set()
            await asyncio.Event().wait()
            raise

    monkeypatch.setattr(holder_module, "read_stream", read_slow_to_cancel)
    return holding


async def test_a_hold_cancelled_while_its_cleanup_waits_on_its_tasks_logs_its_failure_and_settles_its_end(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    drained = RuntimeError("the queue's read failed")
    _read_failing_once_a_fail_is_pending(monkeypatch, drained)
    cleanup_waits = _listener_slow_to_take_its_cancel(monkeypatch)
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    caplog.set_level(logging.WARNING)
    session_id, holder, task = await _a_kind_s_failure_written_while_a_turn_runs(world, keep_running=True)
    await asyncio.wait_for(cleanup_waits.wait(), WAIT_TIMEOUT_S)
    assert not task.done()
    await stop_holders()
    assert task.cancelled()
    (logged,) = cancelled_while_ending(caplog, session_id)
    assert logged.levelno == logging.ERROR
    assert logged.exc_info is not None
    assert logged.exc_info[1] is drained
    assert holder.held.hold.ended
    await _executed_by_the_next_holder(world, session_id)


async def test_a_hold_cancelled_while_its_cleanup_waits_after_its_lease_was_taken_writes_the_lease_s_one_line(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    cleanup_waits = _listener_slow_to_take_its_cancel(monkeypatch)
    session_id = await world.opened(keep_running=True)
    holder, task = _HOLDERS[session_id]
    caplog.set_level(logging.WARNING)
    await taken_by_another_worker(session_id)
    await asyncio.wait_for(cleanup_waits.wait(), WAIT_TIMEOUT_S)
    await stop_holders()
    assert task.cancelled()
    lines = tai42_log_lines(caplog)
    assert lines == [
        (
            logging.WARNING,
            f"session {session_id}: its holder still held past TAI_SESSIONS_STOP_SECONDS (0.5); its task is ended",
        ),
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops"),
    ]
    assert holder.held.hold.ended


async def test_a_hold_cancelled_in_its_drain_after_it_ended_on_its_failure_logs_that_failure_and_settles_its_end(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened(keep_running=True)
    holder, task = _HOLDERS[session_id]
    stopping = RuntimeError("the hold's work failed")
    reading = asyncio.Event()

    monkeypatch.setattr(holder_module, "pending_commands", hang_signalling(reading))
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    caplog.set_level(logging.WARNING)
    holder.poke()
    await asyncio.wait_for(reading.wait(), WAIT_TIMEOUT_S)
    holder.held.end_hold_on(stopping)
    await stop_holders()
    assert task.cancelled()
    (logged,) = cancelled_while_ending(caplog, session_id)
    assert logged.exc_info is not None
    assert logged.exc_info[1] is stopping
    assert holder.held.hold.ended


async def test_a_hold_a_door_takes_cancelled_in_the_step_that_served_it_settles_its_end(world: SessionWorld) -> None:
    session_id = await world.opened()
    await stop_holders()
    holder = await taken_by_the_next_holder(session_id)
    task = _HOLDERS[session_id][1]
    task.cancel()
    await poll_until(task.done)
    assert task.cancelled()
    assert holder.held.hold.ended


async def test_a_hold_ended_on_its_worker_s_stop_and_cancelled_past_the_bound_in_its_cleanup_writes_the_stop_s_one_line(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    cleanup_waits = _listener_slow_to_take_its_cancel(monkeypatch)
    session_id = await world.opened(keep_running=True)
    holder, task = _HOLDERS[session_id]
    caplog.set_level(logging.INFO)
    stopping = asyncio.create_task(stop_holders())
    await asyncio.wait_for(cleanup_waits.wait(), WAIT_TIMEOUT_S)
    await stopping
    assert task.cancelled()
    assert holder.held.hold.ended
    assert worker_stop_lines(caplog, session_id) == [
        (
            logging.WARNING,
            f"session {session_id}: its holder still held past TAI_SESSIONS_STOP_SECONDS (0.5); its task is ended",
        ),
        (logging.INFO, f"session {session_id}: its worker stops; the hold ends and its lease lapses"),
    ]
    assert cancelled_while_ending(caplog, session_id) == []
