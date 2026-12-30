"""An input's turn taken up after a lost holder, on a REAL Postgres and Redis: the kind's ``attach`` answers
``mid_turn`` and the turn reads on, the kind handed the input's text as recorded, the usage the lost holder logged the
turn's until the kind reports a newer one, the binding stored with the input applied at the turn's end in the view of
the owner its parts carry. A version move a lost holder left part way, run again by the next, names the
version the session stood on when the move began.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    FinalMessage,
    KindEvent,
    MessageFinalEvent,
    ResolvedInput,
    SessionRuntime,
    TurnUsage,
    UsageEvent,
)
from tai42_contract.sessions import AgentTemplateBody, SessionInput
from tai42_contract.states import (
    StateAttach,
    StateBinding,
    StateContext,
    StateDeclaration,
    StateSubject,
    StateUpdate,
    SubjectCandidates,
)
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.app import instance
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.operations.sessions import get_session, move_session_version
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import moves
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.input_binding import BoundInput, bind_input
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.states import db as states_db
from tai42_skeleton.states import service as states_service
from tai42_skeleton.states.context import state_context

from .._fakes.caller_identity import deployment_caller
from .._fakes.jq_owner_views import serve_owner_views
from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    call_held_between,
    hold_ended,
    holder_lost,
    taken_by_the_next_holder,
    turn_held_open,
    turn_row,
)

pytestmark = pytest.mark.integration

#: The binding's own end, which a session's world records in its place.
_APPLY_UPDATES = BoundInput.apply_updates


async def test_an_input_turn_taken_up_mid_turn_hands_the_kind_the_input_s_recorded_text(world: SessionWorld) -> None:
    session_id, _, task = await turn_held_open(world, "deploy")
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        world.kind.calls.append("attach")
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.turn == 1
    taken_up = world.kind.calls[world.kind.calls.index("attach") :]
    assert [call for call in taken_up if call.startswith("turn ")] == ["turn deploy"]
    assert await world.final_texts(session_id) == ["echo: deploy"]


async def test_an_input_turn_taken_up_mid_turn_keeps_the_usage_its_lost_holder_logged_counted_once(
    world: SessionWorld,
) -> None:
    async def reports_then_holds(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        yield UsageEvent(frame_id="fu-1", data=TurnUsage(input_tokens=3, output_tokens=5, cost_usd=0.25))
        await park_until(world.kind.hold_turn)

    async def ends_reporting_nothing_new(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        yield MessageFinalEvent(frame_id="fu-2", data=FinalMessage(text="done"))

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.turn = reports_then_holds  # type: ignore[method-assign]
    session_id, _, task = await turn_held_open(world, "deploy")
    await world.until_event(session_id, "usage")
    await holder_lost(session_id)
    world.kind.hold_turn.set()
    await hold_ended(task)

    world.kind.turn = ends_reporting_nothing_new  # type: ignore[method-assign]
    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")
    row = await turn_row(session_id, 1)
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (3, 5, 0.25)
    usage = (await get_session(session_id))["usage"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["cost_usd"]) == (3, 5, 0.25)


async def test_an_input_turn_another_holder_ends_writes_its_updates_in_the_view_of_the_stored_owner(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next holder has no identity bound: whose the update is comes from the input's stored binding alone."""
    monkeypatch.setattr(BoundInput, "apply_updates", _APPLY_UPDATES)
    for module in (states_db, states_service):
        monkeypatch.setattr(module, "states_store_configured", lambda: True)
    serve_owner_views(dora='def whose: "dora";')
    states = instance.app.states
    state = f"st_{uuid.uuid4().hex[:12]}"
    subject = StateSubject(target_kind="agent", target_name="helper", kind="thread", key="bridge:line:alice")
    context = StateContext(
        door=SESSIONS_DOOR.door,
        candidates=SubjectCandidates(target_kind="agent", target_name="helper"),
        thread="bridge:line:alice",
        turn_id="m-1",
    )
    names_its_owner = StateUpdate(
        jq=TemplatedText(content='[{op: "set", path: ["whose"], value: whose}, {op: "set", path: ["said"], value: .}]')
    )
    with state_context(SESSIONS_DOOR), deployment_caller():
        await states.put_declaration(
            StateDeclaration(
                name=state,
                schema={"type": "object", "properties": {"whose": {"type": "string"}, "said": {"type": "string"}}},
                subject_kinds=["thread"],
                default_subject_kind="thread",
            )
        )
    bound = await bind_input(
        instance.app,
        StateBinding(states=[StateAttach(state=state, updates=[names_its_owner])]),
        context,
        ShapedInput(text="hi"),
        owner="dora",
    )
    world.route_turns.injected, world.route_turns.binding = bound.shaped, bound.binding

    async def holds(rt: SessionRuntime, turn_input: ResolvedInput) -> AsyncIterator[KindEvent]:
        world.kind.inputs.append(turn_input)
        await park_until(world.kind.hold_turn)
        yield MessageFinalEvent(frame_id="f1", data=FinalMessage(text="done"))

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.turn = holds  # type: ignore[method-assign]
    world.kind.attach = attach  # type: ignore[method-assign]
    session_id = await world.opened()
    replies.session_id = session_id
    world.kind.hold_turn.clear()
    reply_to = {"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        await deliver_input(session_id, SessionInput(text="hi"), reply_to=reply_to)
    await poll_until(lambda: len(world.kind.inputs) == 1)
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    await hold_ended(task)
    assert await states.read(state, subject) is None

    world.kind.hold_turn.set()
    with execution_identity_scope(None):
        await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")

    assert (await turn_row(session_id, 1)).error is None
    assert len(world.kind.inputs) == 2

    async def written() -> bool:
        return await states.read(state, subject) is not None

    await poll_until(written)
    record = await states.read(state, subject)
    assert record is not None
    assert record.data == {"whose": "dora", "said": "done"}


async def test_a_version_move_cut_after_its_first_write_and_run_again_names_the_version_it_began_from(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    await world.idle(session_id)
    await agent_template_store().save_version(
        world.agent, AgentTemplateBody(kind=world.kind.name, instructions="be long")
    )
    waking = asyncio.Event()
    with monkeypatch.context() as patched:
        patched.setattr(moves, "wake_compute", call_held_between(waking, asyncio.Event(), moves.wake_compute))
        await move_session_version(session_id, 2)
        await wait_reached(waking, "the move's wake")
        await holder_lost(session_id)
    record = await read_record(session_id)
    assert record is not None
    assert record.agent_version == 2

    await taken_by_the_next_holder(session_id)

    (moved,) = await world.until_event(session_id, "session.agent_version")
    assert moved.data == {"from": 1, "to": 2}
