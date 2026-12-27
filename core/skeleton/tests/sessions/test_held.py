"""A running turn's end as its waiter reads it, a held session's write and act doors once its hold has ended, a
fenced write that fails ending the hold on its failure, a kind's call marked in flight for its block's span alone, and
a read of the template of a session held without one."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from tai42_contract.sessions import AgentTemplate
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.held import Hold, HoldEndedError, RunningTurn
from tai42_skeleton.sessions.writes import LeaseLostError

from .conftest import ended_hold, held_session, running_turn


def _engine_turn() -> RunningTurn:
    return running_turn(input_id=None, door="engine")


def _input_turn(failure: BaseException | None) -> RunningTurn:
    """An input's turn whose task settles it with ``failure``."""
    turn = running_turn(input_id="in-1", door="api:sessions")

    async def run() -> None:
        turn.failure = failure
        turn.ended.set()

    turn.task = asyncio.create_task(run())
    return turn


async def test_an_input_turn_settled_returns_its_waiter_after_its_task() -> None:
    turn = _input_turn(None)
    await turn.until_ended()
    assert turn.task is not None
    assert turn.task.done()


async def test_an_input_turn_whose_run_failed_raises_the_failure_to_its_waiter_after_its_task() -> None:
    failure = RuntimeError("the end's write failed")
    turn = _input_turn(failure)
    with pytest.raises(RuntimeError) as raised:
        await turn.until_ended()
    assert raised.value is failure
    assert turn.task is not None
    assert turn.task.done()


async def test_an_engine_turn_ended_returns_its_waiter() -> None:
    turn = _engine_turn()
    turn.ended.set()
    await turn.until_ended()


async def test_an_engine_turn_whose_end_failed_raises_the_failure_to_its_waiter() -> None:
    turn = _engine_turn()
    failure = RuntimeError("the end's write failed")
    turn.failure = failure
    turn.ended.set()
    with pytest.raises(RuntimeError) as raised:
        await turn.until_ended()
    assert raised.value is failure


def _opened_writes(monkeypatch: pytest.MonkeyPatch) -> tuple[object, list[tuple[str, tuple[str, ...]]]]:
    """The write ``fenced_write`` opens, and each ``(token, fence_ids)`` it was opened with."""
    write = object()
    opened: list[tuple[str, tuple[str, ...]]] = []

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[object]:
        opened.append((token, fence_ids))
        yield write

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    return write, opened


async def test_a_held_session_whose_hold_ended_refuses_a_write_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, opened = _opened_writes(monkeypatch)
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        async with held_session(ended_hold()).fenced():
            pass
    assert opened == []


async def test_a_held_session_whose_hold_goes_on_opens_its_write_fenced_by_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write, opened = _opened_writes(monkeypatch)
    held = held_session(Hold("t-1"))
    assert held.token == "t-1"
    async with held.fenced() as opened_write:
        assert opened_write is write
    assert opened == [("t-1", ("s-1",))]


def _writes_failing(monkeypatch: pytest.MonkeyPatch, failure: Exception, *, as_it_opens: bool) -> None:
    """Have ``fenced_write`` raise ``failure`` as it opens, as the fence refuses, or as its transaction commits."""

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[object]:
        if as_it_opens:
            raise failure
        yield object()
        raise failure

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)


@pytest.mark.parametrize(
    ("failure", "as_it_opens"),
    [(ConnectionError("database connection reset"), False), (LeaseLostError("s-1"), True)],
    ids=["its-transaction-fails", "its-fence-changes-no-row"],
)
async def test_a_fenced_write_that_fails_ends_the_hold_on_that_failure_and_raises_it(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, as_it_opens: bool
) -> None:
    _writes_failing(monkeypatch, failure, as_it_opens=as_it_opens)
    hold = Hold("t-1")
    with pytest.raises(type(failure)) as raised:
        async with held_session(hold).fenced():
            pass
    assert raised.value is failure
    assert hold.ended
    assert hold.failure is failure
    assert hold.wake.is_set()


async def test_a_fenced_write_an_ended_hold_refuses_keeps_no_failure_and_wakes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _opened_writes(monkeypatch)
    hold = ended_hold()
    with pytest.raises(HoldEndedError):
        async with held_session(hold).fenced():
            pass
    assert hold.failure is None
    assert not hold.wake.is_set()


async def test_a_fork_opened_session_s_view_refuses_a_write_once_its_source_s_hold_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, opened = _opened_writes(monkeypatch)
    source = held_session(Hold("t-1"), session_id="src")
    forked = held_session(source.hold, session_id="frk", held_under="src")
    source.hold.end()
    with pytest.raises(HoldEndedError, match=r"^the hold on session frk has ended$"):
        async with forked.fenced():
            pass
    assert opened == []


async def test_a_fork_opened_session_s_own_hold_after_the_fork_is_not_ended_by_its_source_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write, opened = _opened_writes(monkeypatch)
    source = held_session(Hold("t-1"), session_id="src")
    forked = held_session(source.hold, session_id="frk", held_under="src")
    forked.held_under = None
    await forked.take_a_hold_of_its_own()
    source.hold.end()
    async with forked.fenced() as opened_write:
        assert opened_write is write
    assert opened == [("t-1", ("frk",))]


def _ordered_writes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each fenced write's entry and exit, by its fence ids, in order; a write takes a wake-up between them."""
    order: list[str] = []

    @asynccontextmanager
    async def fenced_write(token: str, fence_ids: tuple[str, ...]) -> AsyncIterator[object]:
        order.append(f"enter {fence_ids}")
        yield object()
        await asyncio.sleep(0)
        order.append(f"exit {fence_ids}")

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    return order


async def _lease_ended(write: object) -> bool:
    return True


async def test_a_fork_s_end_waits_for_the_view_s_write_in_flight_before_its_own_hold_s_lease_ending_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _ordered_writes(monkeypatch)
    source = held_session(Hold("t-1"), session_id="src")
    forked = held_session(source.hold, session_id="frk", held_under="src")

    async def kind_write() -> None:
        async with forked.fenced():
            await asyncio.sleep(0)

    writing = asyncio.create_task(kind_write())
    await asyncio.sleep(0)
    forked.held_under = None
    ending = asyncio.create_task(forked.take_a_hold_of_its_own())
    await asyncio.sleep(0)
    assert not ending.done()
    await ending
    assert writing.done()
    assert forked.hold is not source.hold
    assert await forked.write_ending_the_lease(_lease_ended) is True
    assert order == ["enter ('src', 'frk')", "exit ('src', 'frk')", "enter ('frk',)", "exit ('frk',)"]


async def test_a_fork_opened_view_s_write_waiting_across_the_fork_s_end_runs_under_its_own_hold_s_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _ordered_writes(monkeypatch)
    source = held_session(Hold("t-1"), session_id="src")
    forked = held_session(source.hold, session_id="frk", held_under="src")
    await source.hold._writes.acquire()
    forked.held_under = None
    ending = asyncio.create_task(forked.take_a_hold_of_its_own())
    await asyncio.sleep(0)

    async def kind_write() -> None:
        async with forked.fenced():
            await asyncio.sleep(0)

    writing = asyncio.create_task(kind_write())
    await asyncio.sleep(0)
    source.hold._writes.release()
    await ending
    assert await forked.write_ending_the_lease(_lease_ended) is True
    await writing
    assert order == ["enter ('frk',)", "exit ('frk',)", "enter ('frk',)", "exit ('frk',)"]
    assert not source.hold._writes.locked()


async def test_a_wait_behind_the_writes_in_flight_returns_after_the_write_begun_before_it_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _ordered_writes(monkeypatch)
    held = held_session(Hold("t-1"))

    async def write() -> None:
        async with held.fenced():
            await asyncio.sleep(0)

    writing = asyncio.create_task(write())
    await asyncio.sleep(0)
    await held.after_writes_in_flight()
    order.append("after the writes in flight")
    await writing
    assert order == ["enter ('s-1',)", "exit ('s-1',)", "after the writes in flight"]
    assert not held.hold._writes.locked()


async def test_an_act_an_ended_hold_refuses_is_never_in_flight_through_it() -> None:
    hold = ended_hold()
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        async with held_session(hold).acting():
            pass
    assert hold.acts_done().done()


def test_a_held_session_whose_hold_ended_refuses_an_act() -> None:
    with pytest.raises(HoldEndedError, match=r"^the hold on session s-1 has ended$"):
        held_session(ended_hold()).require_hold()


def test_a_held_session_whose_hold_goes_on_allows_an_act() -> None:
    held_session(Hold("t-1")).require_hold()


def test_a_fork_opened_session_s_view_refuses_an_act_once_its_source_s_hold_ended() -> None:
    source = held_session(Hold("t-1"), session_id="src")
    forked = held_session(source.hold, session_id="frk", held_under="src")
    source.hold.end()
    with pytest.raises(HoldEndedError, match=r"^the hold on session frk has ended$"):
        forked.require_hold()


def test_an_engine_call_whose_block_raises_is_in_flight_no_more_once_the_raise_leaves_it() -> None:
    held = held_session(Hold("t-1"))
    marked: list[str | None] = []

    def start() -> None:
        with held.engine_call_in_flight("start"):
            marked.append(held.engine_call)
            raise RuntimeError("the start raised")

    with pytest.raises(RuntimeError, match=r"^the start raised$"):
        start()
    assert marked == ["start"]
    assert held.engine_call is None


async def test_an_engine_call_whose_block_is_cancelled_is_in_flight_no_more_once_the_cancellation_leaves_it() -> None:
    held = held_session(Hold("t-1"))
    inside = asyncio.Event()

    async def attach() -> None:
        with held.engine_call_in_flight("attach"):
            inside.set()
            await park_until(asyncio.Event())

    task = asyncio.create_task(attach())
    await wait_reached(inside, "the attach's block")
    assert held.engine_call == "attach"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert held.engine_call is None


def test_a_session_held_without_a_template_raises_at_its_read_until_one_is_set() -> None:
    held = held_session(Hold("t-1"))
    held.template = None
    with pytest.raises(LookupError, match=r"^session s-1 is held without its agent's template$"):
        _ = held.template
    template = AgentTemplate(name="assistant", version=2, kind="scripted", instructions="be brief")
    held.template = template
    assert held.template is template
