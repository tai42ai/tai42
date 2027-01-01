"""The steps around a turn and the holder's acts on a REAL Postgres and Redis: each failure written where it happens.

The open's environment, a deleted tool or agent, a turn's inbox, a bridge call met by a stop as it is written, a
rewind the kind refuses and a close that drops a route-delivered input. A turn no route brought converts its files
once, before they are placed, by the lines of the agent's version the session is pinned to and under its own identity.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, ResolvedInput, SessionRuntime
from tai42_contract.app import tai42_app
from tai42_contract.doors import DoorDeclaration
from tai42_contract.sandbox.models import PreparedEnvironment
from tai42_contract.sessions import (
    AGENT_TEMPLATE_KIND,
    AgentTemplate,
    AgentTemplateBody,
    AgentTemplateOwnership,
    RecordInputFire,
    SessionInput,
    SessionOrigin,
    SessionOriginRecord,
)
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateDeclaration,
    StateInjection,
    SubjectCandidates,
)
from tai42_contract.template import TemplatedText
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.state_context import state_context
from tests._held_door import held_door

from tai42_skeleton.app import instance
from tai42_skeleton.interactions.record_input import hand_over_record_input
from tai42_skeleton.media_formats import convert
from tai42_skeleton.media_formats.convert import ConvertingPlace
from tai42_skeleton.operations.sessions import (
    close_session,
    input_seam,
    open_session,
    rewind_session,
    stop_session,
)
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.states import db as states_db

from .._fakes.caller_identity import caller_identity, deployment_caller
from .._fakes.states_gate import set_states_service_gate
from ..media_formats._converting import TO_TEXT
from ._converting_world import PRINCIPAL, ConvertCall, Converting, converting_world
from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    bridge_call_ended,
    hold_ended,
    holder_lost,
    holding_the_bridge_call,
    taken_by_the_next_holder,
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
    async def media_gone(held: Any, turn: int, body: ShapedInput, *_: Any) -> ResolvedInput:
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


# -- The conversion of a turn's files ----------------------------------------

_BEACON_DOOR = DoorDeclaration(name="beacon", identity="record", thread="session", owner="tests.beacon")


@pytest.fixture
async def converting(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Converting]:
    async with converting_world(world, monkeypatch) as served:
        yield served


def _the_call(converting: Converting, *media_ids: str, owner: str = PRINCIPAL, runs_as: str = PRINCIPAL) -> ConvertCall:
    """The one call of a turn over ``media_ids``, given the world's converting agent as its place."""
    place = ConvertingPlace(AGENT_TEMPLATE_KIND, converting.agent)
    return ConvertCall(place, [TO_TEXT], owner, list(media_ids), runs_as)


def _served(media_id: str) -> str:
    return f"/api/interactions/media/{media_id}"


async def _fired(world: SessionWorld, kind: str, target_kind: str, target_name: str, **fields: Any) -> str:
    """The session a fire of the ``kind`` ``beacon`` was handed to."""
    record = SessionOriginRecord.model_validate({"kind": kind, "name": "beacon"})
    fire = RecordInputFire.model_validate(
        {
            "target_kind": target_kind,
            "target_name": target_name,
            "origin": SessionOrigin(record=record, key=uuid.uuid4().hex),
            "input_id": str(uuid.uuid4()),
            "default_input": SessionInput(text="the beacon fired"),
            **fields,
        }
    )
    with held_door(_BEACON_DOOR), state_context(StateContext(door="beacon", candidates=None, thread=None)):
        handed = await hand_over_record_input(fire)
        # The turn reads its door while the declaration stands.
        await world.until_event(handed.session_id, "turn.ended")
    return handed.session_id


async def _sent_by_a_caller(converting: Converting, media_id: str) -> str:
    session_id = await converting.world.opened(agent=converting.agent)
    await converting.send(session_id, media_id)
    await converting.world.until_event(session_id, "turn.ended")
    return session_id


async def _fired_by_a_schedule(converting: Converting, media_id: str) -> str:
    fired = SessionInput(text="see the file", attachments=[media_id])
    return await _fired(converting.world, "schedule", "agent", converting.agent, default_input=fired)


async def _fired_by_a_hook(converting: Converting, media_id: str) -> str:
    fired = SessionInput(text="see the file", attachments=[media_id])
    return await _fired(converting.world, "hook", "agent", converting.agent, default_input=fired)


@pytest.mark.parametrize(
    "enters",
    [
        pytest.param(_sent_by_a_caller, id="caller"),
        pytest.param(_fired_by_a_schedule, id="schedule"),
        pytest.param(_fired_by_a_hook, id="hook"),
    ],
)
async def test_a_turn_no_route_brought_converts_its_file_once_by_the_agent_s_lines(
    converting: Converting, enters: Callable[[Converting, str], Awaitable[str]]
) -> None:
    media_id = await converting.held_by_a_hook()

    session_id = await enters(converting, media_id)

    assert converting.calls == [_the_call(converting, media_id)]
    assert converting.ran == [(_served(media_id), PRINCIPAL)]
    assert await converting.runs() == [("media-conversion", PRINCIPAL, "success")]
    assert await converting.result(media_id) == b"the text"
    assert await converting.world.events_named(session_id, "error") == []
    assert await converting.world.events_named(session_id, "bridge.call") == []
    assert len(converting.world.kind.inputs) == 1


async def test_the_one_call_covers_the_files_a_program_added_and_those_of_the_missed_lines(
    converting: Converting,
) -> None:
    named, added, missed = [await converting.held_by_a_hook() for _ in range(3)]
    session_id = await converting.world.opened(agent=converting.agent)
    built = {
        "text": "see the files",
        "attachments": [named, added],
        "unseen": [{"role": "user", "content": "an earlier file", "attachments": [missed]}],
    }

    default_input = SessionInput(text="see the file", attachments=[named])
    await _fired(converting.world, "hook", "session", session_id, default_input=default_input, built=built)

    assert converting.calls == [_the_call(converting, named, added, missed)]
    assert [source for source, _ in converting.ran] == [_served(media_id) for media_id in (named, added, missed)]


async def test_the_one_call_covers_the_file_a_binding_added(
    converting: Converting, monkeypatch: pytest.MonkeyPatch, empty_jq_library: None
) -> None:
    monkeypatch.setattr(states_db, "states_store_configured", lambda: True)
    set_states_service_gate(monkeypatch, configured=True)
    named, added = [await converting.held_by_a_hook() for _ in range(2)]
    session_id = await converting.world.opened(agent=converting.agent)
    state = f"st_{uuid.uuid4().hex[:12]}"
    with state_context(SESSIONS_DOOR), deployment_caller():
        await instance.app.states.put_declaration(
            StateDeclaration(
                name=state, schema={"type": "object"}, subject_kinds=["thread"], default_subject_kind="thread"
            )
        )
    adds_the_file = StateInjection(jq=TemplatedText(content=f'$input.attachments + ["{added}"]'), into="attachments")

    await _fired(
        converting.world,
        "hook",
        "session",
        session_id,
        default_input=SessionInput(text="see the file", attachments=[named]),
        state_binding=StateBinding(states=[StateAttach(state=state, input_injections=[adds_the_file])]),
        binding_owner=PRINCIPAL,
        state_context=StateContext(
            door="beacon",
            candidates=SubjectCandidates(target_kind="agent", target_name=converting.agent),
            thread="beacon:alice",
        ),
    )

    assert converting.calls == [_the_call(converting, named, added)]
    assert [source for source, _ in converting.ran] == [_served(media_id) for media_id in (named, added)]


async def test_a_failed_conversion_warns_naming_the_agent_and_the_turn_runs(
    converting: Converting, caplog: pytest.LogCaptureFixture
) -> None:
    async def locked(_source: str) -> str:
        raise ValueError("the file is locked")

    converting.answer = locked
    media_id = await converting.upload()
    with caplog.at_level(logging.WARNING, logger=convert.__name__):
        session_id = await _sent_by_a_caller(converting, media_id)

    (warning,) = [record.getMessage() for record in caplog.records if record.name == convert.__name__]
    prefix = f"media conversion: the agent {converting.agent} has a file that was not converted: media {media_id}, "
    assert warning.startswith(f"{prefix}PDF to Text: ")
    assert "the file is locked" in warning
    assert await converting.runs() == [("media-conversion", PRINCIPAL, "error")]
    assert await converting.world.final_texts(session_id) == ["echo: see the file"]


async def test_the_list_of_the_agent_s_owner_as_its_record_stands_decides_the_tool(converting: Converting) -> None:
    for owner in ("alice", "bob"):
        await converting.serve(f"{converting.tool}_{owner}", owner)
    await agent_template_store().set_ownership(converting.agent, AgentTemplateOwnership(owner="alice"))
    session_id = await converting.world.opened(agent=converting.agent)
    first, second = await converting.upload(), await converting.upload()

    await converting.send(session_id, first)
    await converting.world.until_event(session_id, "turn.ended")
    await agent_template_store().set_ownership(converting.agent, AgentTemplateOwnership(owner="bob"))
    await converting.send(session_id, second)
    await converting.world.until_event(session_id, "turn.ended", count=2)

    assert converting.calls == [
        _the_call(converting, first, owner="alice"),
        _the_call(converting, second, owner="bob"),
    ]
    outcomes = [await converting.outcome(media_id) for media_id in (first, second)]
    assert [outcome.tool if outcome is not None else None for outcome in outcomes] == [
        f"{converting.tool}_alice",
        f"{converting.tool}_bob",
    ]


async def test_an_input_s_key_is_the_identity_its_files_are_converted_under(
    converting: Converting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def rebuilt(key: str) -> Any:
        return caller_identity(key, owner="bob")

    monkeypatch.setattr(input_seam, "acting_key", lambda: "key-1")
    monkeypatch.setattr(turns, "rebuild_execution_identity", rebuilt)
    media_id = await converting.upload()

    await _sent_by_a_caller(converting, media_id)

    assert converting.calls == [_the_call(converting, media_id, runs_as="bob")]
    assert converting.ran == [(_served(media_id), "bob")]


async def test_a_file_uploaded_for_a_run_set_for_once_is_the_input_s_before_it_is_converted(
    converting: Converting,
) -> None:
    from tai42_skeleton.operations.schedule_inputs import create_input_schedule
    from tai42_skeleton.routers.schedules import API_SCHEDULES_DOOR

    media_id = await converting.upload()
    owned: list[tuple[bool, str | None]] = []

    async def reads(_source: str) -> str:
        meta = await converting.meta(media_id)
        owned.append((meta.pending, meta.bound_record_kind))
        return "the text"

    converting.answer = reads
    with (
        held_door(API_SCHEDULES_DOOR),
        state_context(StateContext(door=API_SCHEDULES_DOOR.name, candidates=None, thread=None)),
    ):
        handed = await create_input_schedule(
            "agent",
            converting.agent,
            SessionInput(text="once now", attachments=[media_id]),
            cadence=None,
            schedule_name=None,
            runs_as=None,
            subject=None,
            state_binding=None,
            contract=None,
        )
        await converting.world.until_event(handed["session_id"], "turn.ended")

    assert converting.calls == [_the_call(converting, media_id)]
    assert owned == [(False, "input")]
    assert await converting.result(media_id) == b"the text"


async def test_a_turn_taken_over_converts_none(converting: Converting) -> None:
    async def mid_turn(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world = converting.world
    session_id = await world.opened(agent=converting.agent)
    world.kind.hold_turn.clear()
    await converting.send(session_id, await converting.upload())
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    world.kind.attach = mid_turn  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")

    assert len(converting.calls) == 1
    assert [len(handed.attachments) for handed in world.kind.inputs] == [1, 0]


async def test_a_session_keeps_the_lines_of_the_version_it_is_pinned_to(converting: Converting) -> None:
    world = converting.world
    session_id = await world.opened(agent=converting.agent)
    body = AgentTemplateBody(kind=world.kind.name, instructions="be brief")
    await agent_template_store().save_version(converting.agent, body)
    pinned, later = await converting.upload(), await converting.upload()

    await converting.send(session_id, pinned)
    await world.until_event(session_id, "turn.ended")
    await _sent_by_a_caller(converting, later)

    assert converting.calls == [_the_call(converting, pinned)]
    assert await converting.outcome(later) is None


async def test_a_turn_a_route_brought_never_has_the_agent_s_lines(converting: Converting, replies: SentReplies) -> None:
    media_id = await converting.held_by_a_hook()
    session_id = replies.session_id = await converting.world.opened(agent=converting.agent)
    reply_to = {"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        await deliver_input(session_id, SessionInput(text="see", attachments=[media_id]), reply_to=reply_to)
    await converting.world.until_event(session_id, "turn.ended")

    assert converting.calls == []
    assert len(converting.world.kind.inputs) == 1
