"""What a turn sends to the address it answers to, on a REAL Postgres and Redis.

A route-delivered input's turn sends each ``message.final`` of its own to the input's ``reply_to`` as it is written,
none of its works'; an input it drops is answered ``unavailable`` and a turn that ends with no final ``error``, one
stopped before its kind ran nothing; an engine-originated turn of a route-opened session sends its finals to the
record's ``origin`` and nothing where it ends with none. Each send follows the commit of the event it answers, the
command done after the last; a holder lost before a send is followed by one that sends it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    FinalMessage,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    ResolvedInput,
    SessionRuntime,
    TurnRuntime,
)
from tai42_contract.sessions import SessionInput, SessionOrigin, SessionOriginRecord
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session, stop_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.queue import pending_engine_turns
from tai42_skeleton.sessions.store import read_record

from .conftest import (
    ENGINE_ORIGIN,
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    call_held_between,
    commands_taken_and_done,
    hold_ended,
    holder_failures,
    holder_lost,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_MESSAGE = "m-1"

_REPLY_TO = {"route": "line", "address": "alice", "message_id": _MESSAGE, "inbound_kind": "message"}

_ORIGIN = SessionOrigin(record=SessionOriginRecord(kind="route", name="line"), key="alice").model_dump_json()


async def _origin_set(session_id: str, origin: str = _ORIGIN) -> None:
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET origin = %s::jsonb WHERE id = %s", (origin, session_id))


async def _delivered(session_id: str, text: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text=text), reply_to=_REPLY_TO)


def _final(
    session_id: str, seq: int | None, text: str, *, engine: bool = False, address: str = "alice"
) -> SessionReply:
    return SessionReply(
        reply_id=f"session-{session_id}-{seq}",
        route_name="line",
        address=address,
        text=text,
        inbound_kind="message",
        engine_originated=engine,
        session_id=session_id,
        turn_message_id=None if engine else _MESSAGE,
    )


def _line(session_id: str, input_id: str, line: str) -> SessionReply:
    return SessionReply(
        reply_id=f"session-{session_id}-input-{input_id}",
        route_name="line",
        address="alice",
        text=None,
        inbound_kind="message",
        line=line,  # type: ignore[arg-type]
        turn_message_id=_MESSAGE,
    )


async def test_a_route_delivered_turn_sends_its_own_final_then_its_command_is_done(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await until_commands_done(world, session_id, "input")

    (final,) = await world.events_named(session_id, "message.final")
    assert replies.sent == [_final(session_id, final.seq, "echo: hi")]
    assert replies.command_states == [[(True, False)]]
    await world.released(session_id)


async def test_an_input_from_no_route_sends_nothing(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    assert replies.sent == []


async def test_a_work_s_final_carries_its_work_id_and_goes_to_no_address(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.start_work = "w1"
    await _delivered(session_id, "work")
    await until_commands_done(world, session_id, "input")

    await world.runtime.work("w1").emit(MessageFinalEvent(frame_id="fw-final", data=FinalMessage(text="later")))

    finals = await world.events_named(session_id, "message.final")
    assert [(event.data["text"], event.work_id) for event in finals] == [
        ("echo: work", None),
        ("later", "w1"),
    ]
    assert replies.sent == [_final(session_id, finals[0].seq, "echo: work")]


async def test_an_input_dropped_by_a_close_is_answered_unavailable_after_its_drop(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "first")
    queued = await _delivered(session_id, "second")
    await close_session(session_id, force=True)
    await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "input", count=2)

    assert replies.sent == [_line(session_id, queued["input_id"], "unavailable")]
    assert replies.command_states == [[(True, True), (True, False)]]
    await world.released(session_id)


async def test_a_route_delivered_turn_that_ends_with_no_final_is_answered_error(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def failing_turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        raise RuntimeError("engine broke")
        yield  # pragma: no cover - makes this a generator

    world.kind.turn = failing_turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    sent = await _delivered(session_id, "hi")
    await until_commands_done(world, session_id, "input")

    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": "engine broke", "fails_turn": True}
    assert replies.sent == [_line(session_id, sent["input_id"], "error")]
    assert replies.command_states == [[(True, False)]]
    await world.released(session_id)


async def test_a_message_is_unanswered_until_the_line_its_force_stopped_turn_owes_is_sent(
    world: SessionWorld, replies: SentReplies
) -> None:
    async def stopped_before_its_final(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        yield MessageDeltaEvent(frame_id="fd", data=MessageText(text="echo"))
        await park_until(world.kind.hold_turn)

    world.kind.turn = stopped_before_its_final  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    sent = await _delivered(session_id, "hi")
    await world.until_turn_running(session_id, 1)
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]

    await close_session(session_id, force=True)
    await until_commands_done(world, session_id, "input")

    assert replies.sent == [_line(session_id, sent["input_id"], "error")]
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    await world.released(session_id)


@pytest.mark.parametrize("holder_is_lost", [False, True], ids=["the turn's holder", "the next holder"])
async def test_a_turn_stopped_before_its_kind_ran_sends_no_line_whichever_holder_finishes_its_command(
    world: SessionWorld,
    replies: SentReplies,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    holder_is_lost: bool,
) -> None:
    async def lost(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("worker lost")

    placing, released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "resolve_attachments", call_held_between(placing, released, turns.resolve_attachments))
    if holder_is_lost:
        monkeypatch.setattr(turns, "finish_answered", lost)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, "hi")
    await wait_reached(placing, "the turn's files")

    await stop_session(session_id)
    await until_commands_done(world, session_id, "stop")
    released.set()
    if holder_is_lost:
        await world.until_holder_failed(caplog, session_id)
        assert await commands_taken_and_done(session_id, "input") == [(True, False)]
        await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")

    (ended,) = await world.events_named(session_id, "turn.ended")
    assert (ended.data["stopped"], ended.data["stopped_before_kind"]) == (True, True)
    assert world.kind.inputs == []
    assert replies.sent == []


async def test_a_line_a_lost_holder_never_sent_is_sent_by_the_next_holder(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "first")
    queued = await _delivered(session_id, "second")
    replies.fail_next = ConnectionError("worker lost")
    await close_session(session_id, force=True)
    await world.until_event(session_id, "input.dropped")

    async def failed() -> bool:
        return bool(holder_failures(caplog, session_id))

    await poll_until(failed)
    assert (True, False) in await commands_taken_and_done(session_id, "input")

    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input", count=2)
    assert replies.sent == [_line(session_id, queued["input_id"], "unavailable")]


async def _attached_mid_turn(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "mid_turn"


async def test_a_final_whose_send_failed_is_sent_by_the_holder_that_takes_its_turn_up(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
    numbers: list[int] = []

    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        numbers.append(turn_input.turn)
        if len(numbers) == 1:
            yield MessageFinalEvent(frame_id="ff1", data=FinalMessage(text="first"))
        yield MessageFinalEvent(frame_id="ff2", data=FinalMessage(text="second"))

    world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    replies.fail_next = ConnectionError("worker lost")
    await _delivered(session_id, "hi")
    await world.until_holder_failed(caplog, session_id)
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]
    await holder_lost(session_id)

    world.kind.attach = _attached_mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")

    first, second = await world.events_named(session_id, "message.final")
    assert replies.sent == [_final(session_id, first.seq, "first"), _final(session_id, second.seq, "second")]
    assert await world.events_named(session_id, "error") == []
    assert numbers == [first.turn, first.turn]


async def _attached_idle(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "idle"


async def _attached_gone(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
    return "gone"


async def _input_turn_left_by_a_lost_holder(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture, *, final_written: bool
) -> tuple[str, str]:
    """A session whose route-delivered input's turn runs under a holder then lost: with ``final_written``, the turn
    wrote the final ``first`` and its send failed; else the turn wrote none. The session's id and the input's."""
    if final_written:

        async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
            yield MessageFinalEvent(frame_id="ff1", data=FinalMessage(text="first"))

        world.kind.turn = turn  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    if final_written:
        replies.fail_next = ConnectionError("worker lost")
        sent = await _delivered(session_id, "hi")
        await world.until_holder_failed(caplog, session_id)
        await holder_lost(session_id)
    else:
        world.kind.hold_turn.clear()
        sent = await _delivered(session_id, "hi")
        await world.until_event(session_id, "turn.started")
        _, task = _HOLDERS[session_id]
        await holder_lost(session_id)
        world.kind.hold_turn.set()
        await hold_ended(task)
    return session_id, str(sent["input_id"])


async def _ended_worker_lost_at_the_take_over(world: SessionWorld, session_id: str, end: str) -> None:
    """The next holder takes the session over and ends its open turn ``worker lost`` by ``end``."""
    if end == "attach answers idle":
        world.kind.attach = _attached_idle  # type: ignore[method-assign]
    elif end == "attach answers gone":
        world.kind.attach = _attached_gone  # type: ignore[method-assign]
    else:
        record = await read_record(session_id)
        assert record is not None
        assert record.sandbox_session_id is not None
        await world.sandbox.sleep_session(record.sandbox_session_id)
    await taken_by_the_next_holder(session_id)


async def _ended_turn_cause(world: SessionWorld, session_id: str) -> str:
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    return str(ended.data["cause"])


@pytest.mark.parametrize("final_written", [True, False], ids=["final written", "no final"])
@pytest.mark.parametrize("end", ["attach answers idle", "attach answers gone", "compute asleep"])
async def test_an_input_turn_a_take_over_ends_worker_lost_reaches_its_address_with_each_final_or_the_error_line(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture, end: str, final_written: bool
) -> None:
    session_id, input_id = await _input_turn_left_by_a_lost_holder(world, replies, caplog, final_written=final_written)
    await _ended_worker_lost_at_the_take_over(world, session_id, end)
    await until_commands_done(world, session_id, "input")

    assert await _ended_turn_cause(world, session_id) == "worker lost"
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    finals = await world.events_named(session_id, "message.final")
    if final_written:
        (final,) = finals
        assert set(replies.sent) == {_final(session_id, final.seq, "first")}
    else:
        assert finals == []
        assert set(replies.sent) == {_line(session_id, input_id, "error")}


async def _engine_turn_whose_final_send_failed(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> str:
    """A route-opened session held running whose engine turn wrote the final ``first``, its send failed and its
    holder lost; its id."""
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    replies.fail_next = ConnectionError("worker lost")
    with pytest.raises(ConnectionError, match=r"^worker lost$"):
        await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="first")))
    await world.until_holder_failed(caplog, session_id)
    await holder_lost(session_id)
    return session_id


async def test_an_engine_turn_s_final_whose_send_failed_is_sent_by_the_holder_that_takes_its_turn_up(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _engine_turn_whose_final_send_failed(world, replies, caplog)
    taken_up: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        taken_up.set_result(await rt.open_turn(ENGINE_ORIGIN, "fe1"))
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    resumed = await asyncio.wait_for(taken_up, timeout=WAIT_TIMEOUT_S)
    await resumed.emit(MessageFinalEvent(frame_id="fe3", data=FinalMessage(text="second")))
    await resumed.end()
    await until_commands_done(world, session_id, "engine_turn")

    first, second = await world.events_named(session_id, "message.final")
    assert replies.sent == [
        _final(session_id, first.seq, "first", engine=True),
        _final(session_id, second.seq, "second", engine=True),
    ]


async def test_an_engine_turn_a_take_over_ends_worker_lost_reaches_its_origin_with_its_final_and_nothing_else(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _engine_turn_whose_final_send_failed(world, replies, caplog)
    world.kind.attach = _attached_idle  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "engine_turn")

    assert await _ended_turn_cause(world, session_id) == "worker lost"
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]
    (final,) = await world.events_named(session_id, "message.final")
    assert set(replies.sent) == {_final(session_id, final.seq, "first", engine=True)}


async def test_an_engine_turn_of_a_route_opened_session_sends_its_finals_to_the_origin(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    await turn.end()
    await until_commands_done(world, session_id, "engine_turn")

    (final,) = await world.events_named(session_id, "message.final")
    assert replies.sent == [_final(session_id, final.seq, "woke up", engine=True)]
    assert replies.command_states == [[(True, False)]]


async def test_an_engine_turn_s_final_is_owed_its_origin_until_its_command_is_done_and_a_forced_close_ends_it(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")

    async def interrupt(rt: SessionRuntime) -> None:
        await turn.end()

    world.kind.interrupt = interrupt  # type: ignore[method-assign]
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, False)]

    await close_session(session_id, force=True)
    await until_commands_done(world, session_id, "engine_turn")

    (final,) = await world.events_named(session_id, "message.final")
    assert replies.sent == [_final(session_id, final.seq, "woke up", engine=True)]
    assert await pending_engine_turns(session_id) == []
    (ended,) = await world.events_named(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    await world.released(session_id)


async def _engine_turn_said(world: SessionWorld, replies: SentReplies, origin: str, text: str) -> str:
    """Open a session whose record's ``origin`` is ``origin``, its engine's turn saying ``text``; the session."""
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id, origin)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text=text)))
    await turn.end()
    await until_commands_done(world, session_id, "engine_turn")
    return session_id


async def test_an_engine_turn_of_a_linked_person_s_session_sends_its_finals_to_the_person_s_key(
    world: SessionWorld, replies: SentReplies
) -> None:
    origin = json.dumps({"record": {"kind": "route", "name": "line"}, "key": "@person:p-1"})

    session_id = await _engine_turn_said(world, replies, origin, "woke up")

    (final,) = await world.events_named(session_id, "message.final")
    assert replies.sent == [_final(session_id, final.seq, "woke up", engine=True, address="@person:p-1")]


@pytest.mark.parametrize("kind", ["schedule", "hook"])
async def test_an_engine_turn_of_a_session_a_schedule_or_a_hook_opened_sends_nothing(
    world: SessionWorld, replies: SentReplies, kind: str
) -> None:
    origin = json.dumps({"record": {"kind": kind, "name": "nightly"}, "key": "k-1"})

    await _engine_turn_said(world, replies, origin, "woke up")

    assert replies.sent == []


async def test_an_engine_turn_that_ends_with_no_final_sends_nothing(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.end()
    await until_commands_done(world, session_id, "engine_turn")

    assert replies.sent == []
