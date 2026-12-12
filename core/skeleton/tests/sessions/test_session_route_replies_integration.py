"""What a turn sends to the address it answers to, on a REAL Postgres and Redis.

A route-delivered input's turn sends each ``message.final`` of its own to the input's ``reply_to`` as it is written,
none of its works'; an input it drops is answered ``unavailable`` and a turn that ends with no final ``error``; an
engine-originated turn of a route-opened session sends its finals to the record's ``origin`` and nothing where it
ends with none. Each send follows the commit of the event it answers, the command done after the last; a holder
lost before a send is followed by one that sends it.

OPT-IN (the harness in ``conftest.py``).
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
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    TurnRuntime,
)
from tai42_contract.sessions import SessionInput
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.address_reply import SessionReply

from .conftest import (
    ENGINE_ORIGIN,
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    commands_taken_and_done,
    holder_failures,
    holder_lost,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_REPLY_TO = {"route": "line", "address": "alice"}

_ORIGIN = json.dumps(_REPLY_TO)


async def _origin_set(session_id: str) -> None:
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET origin = %s::jsonb WHERE id = %s", (_ORIGIN, session_id))


async def _delivered(session_id: str, text: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text=text), reply_to=_REPLY_TO)


def _final(session_id: str, seq: int | None, text: str, *, engine: bool = False) -> SessionReply:
    return SessionReply(
        reply_id=f"session-{session_id}-{seq}", route_name="line", address="alice", text=text, engine_originated=engine
    )


def _line(session_id: str, input_id: str, line: str) -> SessionReply:
    return SessionReply(
        reply_id=f"session-{session_id}-input-{input_id}",
        route_name="line",
        address="alice",
        text=None,
        line=line,  # type: ignore[arg-type]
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
    assert error.data == {"code": "turn_failed", "message": "engine broke"}
    assert replies.sent == [_line(session_id, sent["input_id"], "error")]
    assert replies.command_states == [[(True, False)]]
    await world.released(session_id)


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
    runs = 0

    async def turn(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[Any]:
        nonlocal runs
        runs += 1
        if runs == 1:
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


async def test_an_engine_turn_s_final_whose_send_failed_is_sent_by_the_holder_that_takes_its_turn_up(
    world: SessionWorld, replies: SentReplies, caplog: pytest.LogCaptureFixture
) -> None:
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


async def test_an_engine_turn_that_ends_with_no_final_sends_nothing(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    await _origin_set(session_id)
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.end()
    await until_commands_done(world, session_id, "engine_turn")

    assert replies.sent == []
