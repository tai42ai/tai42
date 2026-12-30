"""A route's stop naming the input it delivered, on a REAL Postgres and Redis.

The stop ends the turn the input started where it runs, drops the input ``superseded`` where it still waits on the
queue, and does nothing where its turn has ended; one pending when the input's turn would start drops the input in that
``turn.started`` write, with no turn. A turn it ended owes its address no error line, and an input it dropped no line.
A stop, or an ask's expiry that kills its turn, between the turn's last event and its end leaves it to end as it went.
A turn Studio or the engine started on the session runs on to its own end.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedInput
from tai42_contract.app import tai42_app
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateContext
from tai42_kit.time_testing import park_until, poll_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.session_acts import stop_input
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.answer_continuation import session_answer
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    asks_stored,
    call_held_between,
    notifications_on_the_real_redis,
    turn_row,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_NEWER = "m-2"


async def _delivered(session_id: str, text: str, message_id: str = "m-1") -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(
            session_id,
            SessionInput(text=text),
            reply_to={"route": "line", "address": "alice", "message_id": message_id, "inbound_kind": "message"},
        )


async def test_a_stop_naming_the_running_turn_s_input_ends_it_stopped(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    answer = await _delivered(session_id, "one")
    await world.until_event(session_id, "turn.started")

    await stop_input(session_id, answer["input_id"], _NEWER)
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert ended.data["stopped"] is True
    assert "interrupt" in world.kind.calls
    assert [(reply.text, reply.line) for reply in replies.sent] == [("echo: one", None)]


async def test_a_turn_the_stop_ends_before_its_kind_runs_sends_its_address_no_error_line(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    placing = asyncio.Event()
    released = asyncio.Event()
    place = turns.resolve_attachments

    async def placed_once_released(*args: Any) -> ResolvedInput:
        placing.set()
        await park_until(released)
        return await place(*args)

    monkeypatch.setattr(turns, "resolve_attachments", placed_once_released)
    session_id = await world.opened()
    replies.session_id = session_id
    answer = await _delivered(session_id, "one")
    await wait_reached(placing, "the turn's files")

    await stop_input(session_id, answer["input_id"], _NEWER)
    await until_commands_done(world, session_id, "stop")
    released.set()
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert ended.data["stopped"] is True
    assert world.kind.inputs == []
    assert replies.sent == []


async def test_a_stop_naming_a_queued_input_drops_it_superseded_with_no_turn_and_sends_nothing(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "another thread's")
    answer = await _delivered(session_id, "one")
    assert answer["turn"] is None

    await stop_input(session_id, answer["input_id"], _NEWER)
    (dropped,) = await world.until_event(session_id, "input.dropped")
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input", count=2)

    assert (dropped.data["input_id"], dropped.data["cause"], dropped.turn) == (answer["input_id"], "superseded", 0)
    assert len(await world.events_named(session_id, "turn.started")) == 1
    assert [handed.text for handed in world.kind.inputs] == ["another thread's"]
    assert replies.sent == []


async def test_a_stop_naming_an_input_whose_turn_ended_does_nothing(world: SessionWorld, replies: SentReplies) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    answer = await _delivered(session_id, "one")
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")
    before = await world.event_names(session_id)

    await stop_input(session_id, answer["input_id"], _NEWER)
    await until_commands_done(world, session_id, "stop")

    assert await world.event_names(session_id) == before
    assert [reply.text for reply in replies.sent] == ["echo: one"]


async def test_a_stop_pending_when_the_input_s_turn_would_start_drops_it_in_that_write(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    world.route_turns.hold_open.clear()
    delivering = asyncio.ensure_future(_delivered(session_id, "one"))
    await wait_reached(world.route_turns.opening_reached, "the route's opening of the input's turn")
    (received,) = await world.events_named(session_id, "input.received")

    await stop_input(session_id, received.data["input_id"], _NEWER)
    world.route_turns.hold_open.set()
    (dropped,) = await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "stop")
    answer = await delivering

    assert (dropped.data["cause"], answer["turn"]) == ("superseded", None)
    assert await world.events_named(session_id, "turn.started") == []
    assert world.kind.inputs == []
    assert replies.sent == []


async def test_a_stop_leaves_the_turn_studio_started_on_the_session_running(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "from studio")
    answer = await _delivered(session_id, "one")

    await stop_input(session_id, answer["input_id"], _NEWER)
    (dropped,) = await world.until_event(session_id, "input.dropped")
    world.kind.hold_turn.set()
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input", count=2)

    assert (dropped.data["input_id"], dropped.data["cause"]) == (answer["input_id"], "superseded")
    assert ended.data["stopped"] is False
    assert "interrupt" not in world.kind.calls
    assert [handed.text for handed in world.kind.inputs] == ["from studio"]


async def test_a_stop_leaves_the_turn_the_engine_started_on_the_session_running(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id, engine_turn = await world.opened_with_an_engine_turn()
    replies.session_id = session_id
    answer = await _delivered(session_id, "one")

    await stop_input(session_id, answer["input_id"], _NEWER)
    (dropped,) = await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "stop")
    await engine_turn.end()
    (ended,) = await world.until_event(session_id, "turn.ended")

    assert (dropped.data["input_id"], dropped.data["cause"]) == (answer["input_id"], "superseded")
    assert ended.data["stopped"] is False
    assert "interrupt" not in world.kind.calls
    assert world.kind.inputs == []


def _turn_ends_held(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold every turn between its last event and its end: the event set there, and the one that lets it end."""
    events_ended, released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "end_turn_binding", call_held_between(events_ended, released, turns.end_turn_binding))
    return events_ended, released


async def _command_executed(world: SessionWorld, session_id: str, kind: str) -> None:
    """Wait until the session's ``kind`` command is done and its holder's act on it is over."""
    await until_commands_done(world, session_id, kind)
    holder = held_here(session_id)
    assert holder is not None
    await poll_until(lambda: not holder._acting)


async def test_a_stop_between_the_turn_s_last_event_and_its_end_leaves_it_to_end_as_it_went(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    events_ended, released = _turn_ends_held(monkeypatch)
    session_id = await world.opened()
    replies.session_id = session_id
    answer = await _delivered(session_id, "one")
    await wait_reached(events_ended, "the end of the turn's events")

    await stop_input(session_id, answer["input_id"], _NEWER)
    await _command_executed(world, session_id, "stop")
    released.set()
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert ended.data["stopped"] is False
    assert (await turn_row(session_id, 1)).outcome == "success"
    assert "interrupt" not in world.kind.calls
    assert [reply.text for reply in replies.sent] == ["echo: one"]


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def test_an_ask_that_kills_its_turn_expiring_after_the_turn_s_last_event_leaves_it_to_end_as_it_went(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    events_ended, released = _turn_ends_held(monkeypatch)
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "kill"}
    session_id = await world.opened()
    await world.send(session_id, "one")
    await wait_reached(events_ended, "the end of the turn's events")
    (asked,) = await asks_stored(world, session_id)

    ask_id = str(asked.data["ask_id"])
    context = StateContext(door="continuation", candidates=None, thread=session_id, run=None)
    with state_context(context), resume_origin(ask_id):
        await session_answer(ask_id, {"answer": None, "reply_to": None, "params": None}, EXPIRY_ANSWERED_BY)
    await _command_executed(world, session_id, "answer")
    released.set()
    (ended,) = await world.until_event(session_id, "turn.ended")

    assert ended.data["stopped"] is False
    assert "cause" not in ended.data
    assert (await turn_row(session_id, 1)).outcome == "success"
    assert "interrupt" not in world.kind.calls
