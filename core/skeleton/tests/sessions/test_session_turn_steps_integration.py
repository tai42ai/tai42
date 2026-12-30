"""The steps around a turn and the holder's acts on a REAL Postgres and Redis: each failure written where it happens.

The open's environment, a deleted tool or agent, a turn's inbox, a bridge call met by a stop as it is written, a
rewind the kind refuses and a close that drops a route-delivered input.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import ResolvedInput, SessionRuntime
from tai42_contract.app import tai42_app
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import AgentTemplate, SessionInput
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.operations.sessions import close_session, open_session, rewind_session, stop_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.running_holders import held_here
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.template_store import agent_template_store

from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    bridge_call_ended,
    holding_the_bridge_call,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_ECHO = "turn_steps_probe_echo"


@pytest.fixture
async def echo_tool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[str]]:
    """A tool in every session's reach that records each payload it answers."""
    answered: list[str] = []

    @tai42_app.tools.tool(force=True)
    async def turn_steps_probe_echo(payload: str) -> str:
        """Answer the payload."""
        answered.append(payload)
        return payload

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["turn_steps_probe_*"]')
    reset_all_settings()
    try:
        yield answered
    finally:
        tai42_app.tools.remove_tool(_ECHO)


async def test_an_environment_the_kind_cannot_give_fails_the_open_under_its_code(world: SessionWorld) -> None:
    def no_environment(template: AgentTemplate) -> PreparedEnvironment:
        raise ValueError("bad kind_settings")

    world.kind.environment = no_environment  # type: ignore[method-assign]
    view = await open_session(agent=world.agent)
    (failed,) = await world.until_event(view["id"], "session.failed")
    assert failed.data == {"code": "open_failed", "message": "bad kind_settings"}
    await world.released(view["id"])


def _register_echo() -> None:
    @tai42_app.tools.tool(force=True)
    async def turn_steps_probe_echo(payload: str) -> str:
        """Answer the payload."""
        return payload


async def test_a_turn_whose_template_names_a_deleted_tool_is_refused_and_the_session_stands(
    world: SessionWorld, replies: SentReplies, echo_tool: list[str]
) -> None:
    view = await open_session(agent=await world.agent_naming(_ECHO))
    session_id = replies.session_id = str(view["id"])
    await world.until_event(session_id, "session.opened")
    await world.released(session_id)
    tai42_app.tools.remove_tool(_ECHO)
    world.kind.calls.clear()

    assert (await world.send(session_id, "first"))["turn"] is None
    reply_to = {"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        await deliver_input(session_id, SessionInput(text="second"), reply_to=reply_to)
    await until_commands_done(world, session_id, "input", count=2)

    refusals = [(event.turn, event.data) for event in await world.events_named(session_id, "error")]
    assert refusals == [(0, {"code": "held_name_gone", "message": f"tool {_ECHO} does not exist (deleted)"})] * 2
    assert [reply.line for reply in replies.sent] == ["error"]
    assert "turn.started" not in await world.event_names(session_id)
    assert await world.state(session_id) == "idle"

    _register_echo()
    await world.send(session_id, "third")
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.turn == 1
    assert world.kind.listed == [[_ECHO]]


async def test_an_open_leaves_a_deleted_tool_its_template_names_out_of_the_reach(
    world: SessionWorld, echo_tool: list[str]
) -> None:
    agent = await world.agent_naming(_ECHO, "turn_steps_probe_gone")
    view = await open_session(agent=agent)
    session_id = str(view["id"])
    await world.until_event(session_id, "session.opened")
    assert await world.kept_reach(session_id) == [_ECHO]


async def test_a_held_session_s_turn_is_refused_once_its_agent_is_deleted_and_the_session_stands(
    world: SessionWorld,
) -> None:
    agent = await world.agent_naming()
    view = await open_session(agent=agent, keep_running=True)
    session_id = str(view["id"])
    await world.until_event(session_id, "session.opened")
    await agent_template_store().soft_delete(agent)

    assert (await world.send(session_id, "hello"))["turn"] is None
    (refused,) = await world.until_event(session_id, "error")
    assert (refused.turn, refused.data) == (
        0,
        {"code": "held_name_gone", "message": f"agent {agent} does not exist (deleted)"},
    )
    await until_commands_done(world, session_id, "input")
    assert await world.state(session_id) == "idle"


async def test_an_inbox_that_cannot_be_written_ends_the_turn_with_its_error(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def media_gone(held: Any, turn: int, body: ShapedInput) -> ResolvedInput:
        raise LookupError("stored media not found")

    monkeypatch.setattr(turns, "resolve_attachments", media_gone)
    session_id = await world.opened()
    answer = await world.send(session_id, "look")
    assert answer["turn"] == 1
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is False
    (failed,) = await world.events_named(session_id, "error")
    assert (failed.turn, failed.data) == (
        1,
        {"code": "turn_failed", "message": "stored media not found", "fails_turn": True},
    )
    await world.released(session_id)
    assert await world.state(session_id) == "idle"


async def test_a_stop_met_while_a_bridge_call_is_written_ends_that_call_stopped(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch, echo_tool: list[str]
) -> None:
    writing, written = holding_the_bridge_call(monkeypatch)
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _ECHO, {"payload": "after the stop"})]
    await world.send(session_id, "call")
    await asyncio.wait_for(writing.wait(), timeout=WAIT_TIMEOUT_S)
    assert await stop_session(session_id) == {"turn": 1}
    holder = held_here(session_id)
    assert holder is not None
    await poll_until(bridge_call_ended(holder, "c-1", "stopped"))
    assert "interrupt" not in world.kind.calls
    written.set()
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    (result,) = await world.events_named(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": _ECHO, "ok": False, "error": "call c-1 was stopped"}
    assert echo_tool == []
    assert "interrupt" in world.kind.calls


async def test_a_rewind_the_kind_refuses_brings_the_engine_down_before_the_hold_is_released(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()
    await world.send(session_id, "one")
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)

    async def refusing(rt: SessionRuntime, turn: int) -> None:
        world.kind.calls.append(f"rewind {turn}")
        raise RuntimeError("no checkpoint")

    world.kind.rewind = refusing  # type: ignore[assignment]
    world.kind.calls.clear()
    await rewind_session(session_id, turn=1)
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "rewind_refused", "message": "no checkpoint"}
    await world.released(session_id)
    assert world.kind.calls[world.kind.calls.index("rewind 1") :] == ["rewind 1", "shutdown"]


async def test_a_route_delivered_input_dropped_by_a_close_carries_its_reply_address(
    world: SessionWorld, replies: SentReplies
) -> None:
    session_id = await world.opened()
    replies.session_id = session_id
    await world.turn_held(session_id, "first")
    reply_to = {"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        queued = await deliver_input(session_id, SessionInput(text="second"), reply_to=reply_to)
    assert queued["turn"] is None
    await close_session(session_id, force=True)
    (dropped,) = await world.until_event(session_id, "input.dropped")
    assert dropped.data == {
        "input_id": queued["input_id"],
        "text": "second",
        "attachments": [],
        "door": SESSIONS_DOOR.door,
        "reply_to": reply_to,
        "cause": "closed",
    }
    await world.released(session_id)
