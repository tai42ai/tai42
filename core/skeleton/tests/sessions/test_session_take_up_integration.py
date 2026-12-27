"""An input's turn taken up after a lost holder, on a REAL Postgres and Redis: the kind's ``attach`` answers
``mid_turn`` and the turn reads on, the kind handed the input's text as recorded, the usage the lost holder logged the
turn's until the kind reports a newer one. A version move a lost holder left part way, run again by the next, names the
version the session stood on when the move began.
"""

from __future__ import annotations

import asyncio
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
from tai42_contract.sessions import AgentTemplateBody
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.operations.sessions import get_session, move_session_version
from tai42_skeleton.sessions.actor import moves
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store

from .conftest import (
    SessionWorld,
    call_held_between,
    hold_ended,
    holder_lost,
    taken_by_the_next_holder,
    turn_held_open,
    turn_row,
)

pytestmark = pytest.mark.integration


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
