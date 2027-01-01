"""The failure path: one fenced write that posts its compute's end and acts on no compute, the kind's ``fail`` command
executed in one write that takes and marks it done, and the kind-call door whose exit executes it."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tai42_contract.agent_kinds import HoldEnded, RuntimeRefused, SessionRuntime
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import compute
from tai42_skeleton.sessions.actor import failure as failure_module
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.engine import start_engine
from tai42_skeleton.sessions.actor.engine_step import needing_engine
from tai42_skeleton.sessions.actor.failure import (
    KindCall,
    command_done,
    execute_fail,
    execute_pending_fail,
    fail_session,
    fails_under,
    kind_call,
    kind_step,
    nothing_more,
    refuses_as,
)
from tai42_skeleton.sessions.actor.held import Hold, HoldEndedError, WorkerStoppedError
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.queue import Command

from .conftest import ended_hold, fenced_writes_fail, held_session

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


class _Queue:
    """The session's ``fail`` rows as committed: each row's id, payload and whether it is done."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def written(self, code: str, message: str) -> int:
        row_id = 100 + len(self.rows)
        self.rows.append({"id": row_id, "payload": {"code": code, "message": message}, "done": False})
        return row_id

    def pending(self, done_in_the_write: frozenset[int] | set[int] = frozenset()) -> Command | None:
        for row in self.rows:
            if not row["done"] and row["id"] not in done_in_the_write:
                return Command(row["id"], "s-1", "fail", dict(row["payload"]), _NOW, None, None)
        return None


class _Write:
    """A fenced write that records each act in ``acts``; its commands and dones land on the queue as it commits."""

    def __init__(self, acts: list[str], queue: _Queue, state: str) -> None:
        self._acts = acts
        self._queue = queue
        self._state = state
        self.logged: list[Any] = []
        self.commands: list[tuple[str, int]] = []
        self.written: list[tuple[str, str]] = []
        self.done_ids: set[int] = set()

    async def record(self, session_id: str) -> Any:
        return SimpleNamespace(open_work={}, state=self._state, expires_at=_NOW + timedelta(days=1))

    async def now(self) -> datetime:
        return _NOW

    async def append(
        self, session_id: str, turn: int, event: str, data: dict[str, Any], *, work_id: str | None = None
    ) -> None:
        self._acts.append(f"append {event} {data}")
        self.logged.append(SimpleNamespace(session_id=session_id, event=event))

    async def set(self, session_id: str, **fields: Any) -> None:
        self._acts.append(f"set {fields}")

    async def take(self, command_id: int, token: str) -> None:
        self._acts.append(f"take {command_id}")

    async def done(self, command_id: int) -> None:
        self._acts.append(f"done {command_id}")
        self.done_ids.add(command_id)

    async def write_command(self, session_id: str, kind: str, payload: dict[str, Any]) -> None:
        self._acts.append(f"command {kind} {payload}")
        self.written.append((payload["code"], payload["message"]))

    def commit(self) -> None:
        for code, message in self.written:
            self._queue.written(code, message)
        for row in self._queue.rows:
            if row["id"] in self.done_ids:
                row["done"] = True


class _Session:
    """The fakes of the failure path: each act in its order — the fenced write opened and committed, a record read
    outside a write (a round trip), any provider call — and the session's queue of ``fail`` rows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, state: str = "idle") -> None:
        self.acts: list[str] = []
        self.queue = _Queue()
        self.state = state
        self.writes: list[_Write] = []
        session = self

        @asynccontextmanager
        async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[_Write]:
            write = _Write(session.acts, session.queue, session.state)
            session.writes.append(write)
            session.acts.append("write opened")
            yield write
            write.commit()
            session.acts.append("write committed")

        async def read_record(session_id: str) -> Any:
            session.acts.append("record read")
            await asyncio.sleep(0)
            return SimpleNamespace(open_work={})

        async def pending_fail(session_id: str, write: Any = None) -> Command | None:
            await asyncio.sleep(0)
            return session.queue.pending(set() if write is None else write.done_ids)

        class _Sandboxes:
            def require_sandbox(self) -> Any:
                session.acts.append("provider")
                raise AssertionError("the failure path calls no provider")

        monkeypatch.setattr(held_module, "fenced_write", fenced_write)
        monkeypatch.setattr(held_module, "read_record", read_record)
        monkeypatch.setattr(failure_module, "pending_fail", pending_fail)
        monkeypatch.setattr(compute, "tai42_app", SimpleNamespace(sandboxes=_Sandboxes()))

    def pending(self) -> list[dict[str, Any]]:
        return [row["payload"] for row in self.queue.rows if not row["done"]]


_FAILED = [
    "write opened",
    "append session.failed {'code': 'start_failed', 'message': 'x'}",
    "set {'state': 'failed'}",
    "write committed",
]


_COMMAND = cast(Any, SimpleNamespace(id=7, session_id="s-1"))


def _executed(row_id: int, code: str, message: str, *ending: str) -> list[str]:
    """The acts of one write executing ``fail`` row ``row_id`` with the ending's acts."""
    return [
        "write opened",
        f"take {row_id}",
        f"append session.failed {{'code': '{code}', 'message': '{message}'}}",
        "set {'state': 'failed'}",
        *ending,
        f"done {row_id}",
        "write committed",
    ]


async def test_a_failure_on_a_hold_that_ended_is_refused_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(monkeypatch)
    held = held_session(ended_hold())
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        await fail_session(held, "start_failed", "x")
    assert session.acts == []
    assert held.compute_to_end is False


async def test_a_failure_on_a_live_hold_is_its_fenced_write_alone_and_posts_its_compute_s_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    await fail_session(held, "start_failed", "x")
    assert session.acts == _FAILED
    assert held.compute_to_end is True


async def test_a_failure_whose_write_raises_propagates_and_posts_no_compute_s_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    gone = ConnectionError("database connection reset")

    async def ending(write: Any) -> None:
        raise gone

    with pytest.raises(ConnectionError) as raised:
        await fail_session(held, "start_failed", "x", ending)
    assert raised.value is gone
    assert session.acts == _FAILED[:-1]
    assert held.compute_to_end is False


async def test_a_failure_whose_live_publish_fails_is_written_and_posts_its_compute_s_end_as_its_write_door_returns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = _Session(monkeypatch)
    published: list[str] = []

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[_Write]:
        write = _Write(session.acts, session.queue, "idle")
        session.acts.append("write opened")
        yield write
        session.acts.append("write committed")
        await writes._after_commit(cast(Any, write))

    async def publish_events(session_id: str, events: list[Any]) -> None:
        published.append(session_id)
        raise ConnectionError("the live stream is down")

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    monkeypatch.setattr(writes, "publish_events", publish_events)
    held = held_session(Hold("t-1"))
    with caplog.at_level(logging.ERROR):
        await fail_session(held, "start_failed", "x")
    assert session.acts == _FAILED
    assert published == ["s-1"]
    assert [record.getMessage() for record in caplog.records] == [
        "session s-1: the live stream missed 1 committed events"
    ]
    assert held.compute_to_end is True


async def test_a_fail_on_a_live_session_is_taken_failed_with_the_ending_and_done_in_its_one_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    row_id = session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    command = session.queue.pending()
    assert command is not None
    async with held.fenced() as write:
        assert await execute_fail(held, write, command, command_done(_COMMAND, "t-1")) is True
    assert session.acts == _executed(row_id, "engine_lost", "x", "take 7", "done 7")
    assert session.pending() == []
    assert held.compute_to_end is True


async def test_a_fail_on_a_session_that_ended_is_taken_and_done_with_nothing_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch, state="closed")
    row_id = session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    command = session.queue.pending()
    assert command is not None
    async with held.fenced() as write:
        assert await execute_fail(held, write, command, command_done(_COMMAND, "t-1")) is False
    assert session.acts == ["write opened", f"take {row_id}", f"done {row_id}", "write committed"]
    assert session.pending() == []
    assert held.compute_to_end is False


async def test_a_fail_whose_write_raises_propagates_and_stays_pending_with_no_compute_s_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    gone = ConnectionError("database connection reset")

    async def ending(write: Any) -> None:
        raise gone

    command = session.queue.pending()
    assert command is not None
    with pytest.raises(ConnectionError) as raised:
        async with held.fenced() as write:
            await execute_fail(held, write, command, ending)
    assert raised.value is gone
    assert "write committed" not in session.acts
    assert session.pending() == [{"code": "engine_lost", "message": "x"}]
    assert held.compute_to_end is False


async def test_no_pending_fail_in_a_write_executes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    async with held.fenced() as write:
        assert await execute_pending_fail(held, write, nothing_more) is False
    assert session.acts == ["write opened", "write committed"]
    assert held.compute_to_end is False


async def test_the_first_of_two_pending_fails_is_executed_in_the_write_and_the_second_left_in_its_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    first = session.queue.written("engine_lost", "first")
    session.queue.written("engine_auth", "second")
    held = held_session(Hold("t-1"))
    async with held.fenced() as write:
        assert await execute_pending_fail(held, write, nothing_more) is True
    assert session.acts == _executed(first, "engine_lost", "first")
    assert session.pending() == [{"code": "engine_auth", "message": "second"}]


async def test_a_kind_s_failure_on_a_hold_that_ended_is_refused_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(ended_hold())
    holder = Holder(held)
    with pytest.raises(HoldEndedError):
        await holder.fail_from_kind("start_failed", "x")
    assert not holder.held.hold.wake.is_set()
    assert session.acts == []
    assert session.pending() == []


async def test_a_kind_s_failure_is_a_fail_command_written_through_the_fence_that_wakes_the_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    await holder.fail_from_kind("start_failed", "x")
    assert session.acts == [
        "write opened",
        "command fail {'code': 'start_failed', 'message': 'x'}",
        "write committed",
    ]
    assert session.pending() == [{"code": "start_failed", "message": "x"}]
    assert holder.held.hold.wake.is_set()
    assert held.compute_to_end is False


async def test_a_kind_s_failure_whose_write_fails_ends_the_hold_on_that_failure_before_the_kind_meets_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    gone = ConnectionError("database connection reset")
    fenced_writes_fail(monkeypatch, gone)
    holder = Holder(held_session(Hold("t-1")))
    met: list[tuple[ConnectionError, bool, BaseException | None]] = []
    try:
        await holder.runtime.fail("engine_protocol", "a malformed length line")
    except ConnectionError as raised:
        met.append((raised, holder.held.hold.ended, holder.held.hold.failure))
    assert met == [(gone, True, gone)]
    assert holder.held.hold.wake.is_set()
    assert session.pending() == []
    with pytest.raises(HoldEnded) as refused:
        await holder.runtime.fail("engine_protocol", "again")
    assert isinstance(refused.value.__cause__, HoldEndedError)


async def test_two_kind_s_failures_are_two_fail_commands_in_their_order(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(monkeypatch)
    holder = Holder(held_session(Hold("t-1")))
    await holder.fail_from_kind("engine_lost", "first")
    await holder.fail_from_kind("engine_auth", "later")
    assert session.pending() == [
        {"code": "engine_lost", "message": "first"},
        {"code": "engine_auth", "message": "later"},
    ]


def test_a_holder_told_its_worker_stops_wakes_and_does_not_release() -> None:
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    assert holder._may_release() is True
    holder.stop()
    assert held.hold.stop_told is True
    assert holder.held.hold.wake.is_set()
    assert holder._may_release() is False
    with pytest.raises(WorkerStoppedError, match=r"^the worker holding session s-1 stops$"):
        held.read_stop()


async def test_a_kind_s_failure_written_during_a_call_is_executed_at_its_exit_with_that_call_s_ending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    done = command_done(_COMMAND, "t-1")
    failed_in_the_call: list[str] = []

    async def start() -> None:
        await asyncio.create_task(holder.fail_from_kind("start_failed", "x"))
        failed_in_the_call.extend(act for act in session.acts if act.startswith("append"))

    assert await kind_step(held, done, start(), fails_under(held, "start_failed", done)) is False
    assert failed_in_the_call == []
    assert session.acts[3:] == _executed(100, "start_failed", "x", "take 7", "done 7")
    assert session.pending() == []
    assert held.compute_to_end is True


async def test_a_kind_s_failure_written_before_a_call_is_executed_at_its_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _Session(monkeypatch)
    row_id = session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    ran: list[str] = []

    async def place() -> None:
        ran.append("place")

    assert await kind_step(held, nothing_more, place(), fails_under(held, "placement_failed", nothing_more)) is False
    assert ran == ["place"]
    assert session.acts == _executed(row_id, "engine_lost", "x")


async def test_a_kind_s_failure_written_after_a_call_s_exit_is_left_pending_by_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    holder = Holder(held_session(Hold("t-1")))
    listeners: list[asyncio.Task[None]] = []
    exited = asyncio.Event()

    async def fail_once_exited() -> None:
        await wait_reached(exited, "the start step's exit")
        await holder.fail_from_kind("engine_lost", "x")

    async def start() -> None:
        listeners.append(asyncio.create_task(fail_once_exited()))

    held = holder.held
    assert await kind_step(held, nothing_more, start(), fails_under(held, "start_failed", nothing_more)) is True
    exited.set()
    await asyncio.gather(*listeners)
    assert session.pending() == [{"code": "engine_lost", "message": "x"}]
    assert not [act for act in session.acts if act.startswith("append")]


async def test_a_kind_s_failure_pending_on_a_session_that_ended_is_done_at_the_exit_and_the_call_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch, state="closed")
    row_id = session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    async with kind_call(held, nothing_more, fails_under(held, "start_failed", nothing_more)) as call:
        pass
    assert call.ended is False
    assert session.acts == ["write opened", f"take {row_id}", f"done {row_id}", "write committed"]
    assert session.pending() == []


async def test_a_kind_s_failure_whose_execution_at_the_exit_raises_propagates_with_the_kind_s_raise_and_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    reading = _RaisingReading(AssertionError("no raise is read"))
    gone = ConnectionError("database connection reset")
    broke = RuntimeError("the kind broke")

    async def ending(write: Any) -> None:
        raise gone

    with pytest.raises(ConnectionError) as raised:
        async with kind_call(held, ending, reading):
            raise broke
    assert raised.value is gone
    assert raised.value.__context__ is broke
    assert reading.seen == []
    assert session.pending() == [{"code": "engine_lost", "message": "x"}]


async def test_a_kind_call_whose_exit_read_of_the_queue_raises_propagates_with_the_kind_s_raise_and_reads_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    reading = _RaisingReading(AssertionError("no raise is read"))
    gone = ConnectionError("database connection reset")
    broke = RuntimeError("the kind broke")

    async def pending_fail(session_id: str, write: Any = None) -> Command | None:
        raise gone

    monkeypatch.setattr(failure_module, "pending_fail", pending_fail)
    with pytest.raises(ConnectionError) as raised:
        async with kind_call(held, nothing_more, reading):
            raise broke
    assert raised.value is gone
    assert raised.value.__context__ is broke
    assert reading.seen == []
    assert session.acts == []
    assert session.pending() == [{"code": "engine_lost", "message": "x"}]


async def test_a_kind_call_that_raises_fails_the_session_under_the_step_s_code_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))

    async def start() -> None:
        raise RuntimeError

    assert await kind_step(held, nothing_more, start(), fails_under(held, "start_failed", nothing_more)) is False
    assert session.acts == [
        "write opened",
        "append session.failed {'code': 'start_failed', 'message': 'RuntimeError'}",
        "set {'state': 'failed'}",
        "write committed",
    ]


async def test_a_kind_call_that_raises_on_a_session_that_ended_writes_nothing_logs_the_raise_and_the_call_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = _Session(monkeypatch, state="closed")
    held = held_session(Hold("t-1"))

    async def start() -> None:
        raise RuntimeError("the engine went away")

    with caplog.at_level(logging.WARNING):
        assert await kind_step(held, nothing_more, start(), fails_under(held, "start_failed", nothing_more)) is True
    assert session.acts == ["write opened", "write committed"]
    assert held.compute_to_end is False
    assert [record.getMessage() for record in caplog.records if record.levelname == "WARNING"] == [
        "session s-1: the kind raised on a session that has ended; nothing written: "
        "RuntimeError('the engine went away')"
    ]


async def test_a_kind_that_fails_and_then_raises_is_one_failure_its_raise_logged_beside_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    done = command_done(_COMMAND, "t-1")

    async def start() -> None:
        await holder.fail_from_kind("kind_code", "x")
        raise RuntimeError("after its failure")

    with caplog.at_level(logging.WARNING):
        assert await kind_step(held, done, start(), fails_under(held, "start_failed", done)) is False
    assert [act for act in session.acts if act.startswith("append session.failed")] == [
        "append session.failed {'code': 'kind_code', 'message': 'x'}"
    ]
    assert (session.acts.count("take 7"), session.acts.count("done 7")) == (1, 1)
    (warning,) = [record for record in caplog.records if record.levelname == "WARNING"]
    assert warning.getMessage().startswith("session s-1: the kind raised beside its failure")
    assert "after its failure" in warning.getMessage()


async def test_a_kind_call_that_returns_is_read_as_not_ended_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    ran: list[str] = []

    async def start() -> None:
        ran.append("start")

    assert await kind_step(held, nothing_more, start(), fails_under(held, "start_failed", nothing_more)) is True
    assert ran == ["start"]
    assert session.acts == []


async def test_an_engine_that_ends_once_the_kind_s_start_returned_is_its_end_between_turns_written_at_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    refused: list[str] = []
    reports: list[asyncio.Task[None]] = []

    async def report(rt: SessionRuntime) -> None:
        try:
            await rt.engine_gone("the engine ended")
        except (HoldEnded, RuntimeRefused) as exc:
            refused.append(str(exc))

    async def start(rt: SessionRuntime) -> None:
        reports.append(asyncio.create_task(report(rt)))

    held = held_session(Hold("t-1"), kind=SimpleNamespace(start=start))
    holder = Holder(held)
    assert await start_engine(held, holder.runtime, nothing_more) is True
    await asyncio.gather(*reports)
    assert refused == []
    assert held.engine_up is False
    assert held.engine_found_gone is True
    assert session.acts == [
        "write opened",
        "append error {'code': 'engine_gone', 'message': 'the engine ended'}",
        "write committed",
    ]


async def test_a_report_once_start_returned_inside_a_step_ends_the_step_in_its_write_and_the_start_answers_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    opened = held_module.fenced_write

    @asynccontextmanager
    async def round_trip_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[Any]:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        async with opened(token, fence_ids) as write:
            yield write

    monkeypatch.setattr(held_module, "fenced_write", round_trip_write)
    refused: list[str] = []
    reports: list[asyncio.Task[None]] = []

    async def report(rt: SessionRuntime) -> None:
        try:
            await rt.engine_gone("the engine ended")
        except (HoldEnded, RuntimeRefused) as exc:
            refused.append(str(exc))

    async def start(rt: SessionRuntime) -> None:
        reports.append(asyncio.create_task(report(rt)))

    async def ending(write: Any) -> None:
        session.acts.append("step ended")

    held = held_session(Hold("t-1"), kind=SimpleNamespace(start=start))
    holder = Holder(held)
    async with needing_engine(held, ending) as step:
        assert await start_engine(held, holder.runtime, step.ending(ending)) is False
    await asyncio.gather(*reports)
    assert refused == []
    assert held.engine_up is False
    assert step.taken_at_engine_end is True
    assert session.acts == [
        "write opened",
        "append error {'code': 'engine_gone', 'message': 'the engine ended'}",
        "step ended",
        "write committed",
    ]


async def test_a_kind_call_on_a_hold_that_ended_is_refused_before_the_call_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(ended_hold())
    ran: list[str] = []

    async def start() -> None:
        ran.append("start")

    member = start()
    with pytest.raises(HoldEndedError):
        await kind_step(held, nothing_more, member, fails_under(held, "start_failed", nothing_more))
    assert inspect.getcoroutinestate(member) == inspect.CORO_CLOSED
    assert ran == []
    assert session.acts == []


async def test_a_kind_step_at_a_reported_engine_end_on_a_hold_that_ended_is_refused_and_closes_the_member_unrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(ended_hold())
    ran: list[str] = []

    async def start() -> None:
        ran.append("start")

    member = start()
    async with needing_engine(held, nothing_more) as step:
        held.engine_found_gone = True
        with pytest.raises(HoldEndedError):
            await kind_step(held, nothing_more, member, fails_under(held, "start_failed", nothing_more))
    assert inspect.getcoroutinestate(member) == inspect.CORO_CLOSED
    assert step.taken is False
    assert ran == []
    assert session.acts == []


async def test_a_kind_step_cancelled_behind_a_write_in_flight_at_a_reported_engine_end_closes_the_member_unrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    ran: list[str] = []

    async def start() -> None:
        ran.append("start")

    member = start()
    async with needing_engine(held, nothing_more) as step:
        held.engine_found_gone = True
        await held.hold._writes.acquire()
        stepping = asyncio.create_task(
            kind_step(held, nothing_more, member, fails_under(held, "start_failed", nothing_more))
        )
        await asyncio.sleep(0)
        assert not stepping.done()
        stepping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stepping
        held.hold._writes.release()
    assert not held.hold._writes.locked()
    assert inspect.getcoroutinestate(member) == inspect.CORO_CLOSED
    assert step.taken is False
    assert ran == []
    assert session.acts == []


@pytest.mark.parametrize("raises", [False, True])
async def test_a_kind_call_whose_worker_stops_during_it_ends_the_hold_at_its_exit_and_leaves_its_fail_pending(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raises: bool
) -> None:
    session = _Session(monkeypatch)
    session.queue.written("engine_lost", "x")
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    reading = _RaisingReading(AssertionError("no raise is read"))

    async def start() -> None:
        holder.stop()
        if raises:
            raise RuntimeError("the engine went away")

    with caplog.at_level(logging.WARNING), pytest.raises(WorkerStoppedError):
        await kind_step(held, nothing_more, start(), reading)
    assert reading.seen == []
    assert session.acts == []
    assert session.pending() == [{"code": "engine_lost", "message": "x"}]
    warnings = [record.getMessage() for record in caplog.records]
    if raises:
        assert warnings == ["session s-1: the kind raised as its worker stops: RuntimeError('the engine went away')"]
    else:
        assert warnings == []


async def test_a_kind_call_whose_raise_is_a_refusal_leaves_the_command_unapplied_and_fails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    done = command_done(_COMMAND, "t-1")
    async with kind_call(held, done, refuses_as(held, _COMMAND, "rewind_refused")) as call:
        raise RuntimeError("no such point")
    assert call.ended is True
    assert session.acts == [
        "write opened",
        "take 7",
        "append error {'code': 'rewind_refused', 'message': 'no such point'}",
        "done 7",
        "write committed",
    ]
    assert held.compute_to_end is False


async def test_a_kind_call_that_fails_and_then_raises_a_refusal_writes_no_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    holder = Holder(held)
    done = command_done(_COMMAND, "t-1")
    async with kind_call(held, done, refuses_as(held, _COMMAND, "rewind_refused")) as call:
        await holder.fail_from_kind("engine_state_lost", "x")
        raise RuntimeError("after its failure")
    assert call.ended is True
    assert not [act for act in session.acts if "rewind_refused" in act]
    assert [act for act in session.acts if act.startswith("append session.failed")] == [
        "append session.failed {'code': 'engine_state_lost', 'message': 'x'}"
    ]
    assert session.acts.count("done 7") == 1


class _RaisingReading:
    """An ``on_raise`` reading that records the raise it is handed and raises ``raised``."""

    def __init__(self, raised: Exception) -> None:
        self.seen: list[Exception] = []
        self._raised = raised

    async def __call__(self, exc: Exception) -> bool:
        self.seen.append(exc)
        raise self._raised


async def test_a_kind_step_whose_reading_raises_lets_the_reading_s_raise_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    reading = _RaisingReading(ConnectionError("the reading's write failed"))

    async def start() -> None:
        raise RuntimeError("the kind broke")

    with pytest.raises(ConnectionError, match="the reading's write failed"):
        await kind_step(held, nothing_more, start(), reading)
    assert [type(exc) for exc in reading.seen] == [RuntimeError]
    assert session.acts == []


async def test_a_kind_step_whose_reading_raises_that_the_hold_ended_lets_it_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    reading = _RaisingReading(HoldEndedError(held.session_id))

    async def start() -> None:
        raise RuntimeError("the kind broke")

    member = start()
    with pytest.raises(HoldEndedError):
        await kind_step(held, nothing_more, member, reading)
    assert [type(exc) for exc in reading.seen] == [RuntimeError]
    assert inspect.getcoroutinestate(member) == inspect.CORO_CLOSED
    assert session.acts == []


async def test_a_kind_call_whose_reading_raises_lets_the_reading_s_raise_out_with_the_kind_s_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(monkeypatch)
    held = held_session(Hold("t-1"))
    reading = _RaisingReading(ConnectionError("the reading's write failed"))

    broke = RuntimeError("the kind broke")
    calls: list[KindCall] = []

    async def broken() -> None:
        async with kind_call(held, nothing_more, reading) as call:
            calls.append(call)
            raise broke

    with pytest.raises(ConnectionError, match="the reading's write failed") as raised:
        await broken()
    assert raised.value.__context__ is broke
    assert reading.seen == [broke]
    assert [call.ended for call in calls] == [True]
    assert session.acts == []
