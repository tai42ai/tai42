"""A route's stop naming the input it delivered, on a REAL Postgres and Redis.

The stop ends the turn the input started where it runs, drops the input ``superseded`` where it still waits on the
queue, and does nothing where its turn has ended; one pending when the input's turn would start drops the input in that
``turn.started`` write, with no turn. A turn it ended owes its address no error line, and an input it dropped no line.
A turn Studio or the engine started on the session runs on to its own end.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedInput
from tai42_contract.sessions import SessionInput
from tai42_kit.time_testing import park_until, wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.operations.sessions.session_acts import stop_input
from tai42_skeleton.sessions.actor import turns

from .conftest import SESSIONS_DOOR, SentReplies, SessionWorld, until_commands_done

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
