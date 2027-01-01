"""The account ``$current_user`` reads at a session turn's end, on a REAL Postgres and Redis.

The turn's binding's updates and every reply it sends read the account the turn acted as, whichever holder makes them:
the one the turn's row stores.
"""

from __future__ import annotations

from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, FinalMessage, MessageFinalEvent, SessionRuntime
from tai42_contract.sessions import SessionInput, SessionOrigin, SessionOriginRecord
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateUpdate
from tai42_kit.utils.data import run_jq_first
from tai42_kit.utils.data.jq_library import NO_LIBRARY
from tai42_kit.utils.data.jq_library_provider import pinned
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions import address_reply
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.input_binding import InputBinding

from .._fakes.settled_attaches import settled
from .conftest import (
    ENGINE_ORIGIN,
    SESSIONS_DOOR,
    SessionWorld,
    holder_lost,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_BOUND = InputBinding(
    attaches=settled(StateBinding(states=[StateAttach(state="status", updates=[StateUpdate(template_jq="mark")])])),
    state_context=StateContext(door="channel:line", candidates=None, thread="bridge:line:alice", turn_id="m-1"),
)

#: What each act at a turn's end read, in order: the act and the account.
type Read = list[tuple[str, Any]]


async def _current_user() -> Any:
    """The account ``$current_user`` reads in the context of the act that asks."""
    with pinned(NO_LIBRARY):
        return await run_jq_first("$current_user", {})


@pytest.fixture
def read(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> Read:
    acts: Read = []

    async def send(reply: SessionReply) -> None:
        acts.append(("reply", await _current_user()))

    async def apply(*args: Any) -> None:
        acts.append(("updates", await _current_user()))

    monkeypatch.setattr(address_reply, "_sender", send)
    monkeypatch.setattr(world.route_turns, "apply", apply)
    world.route_turns.binding = _BOUND
    return acts


async def _delivered(session_id: str) -> None:
    with state_context(SESSIONS_DOOR):
        await deliver_input(
            session_id,
            SessionInput(text="hi"),
            reply_to={"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"},
        )


async def _acted_as(session_id: str, principal: str) -> None:
    """Have the rows of the session's turns store ``principal``, an account other than the session's owner."""
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE run_index SET principal = %s WHERE session_id = %s", (principal, session_id))


async def test_a_turn_s_reply_and_its_updates_read_the_account_the_turn_acts_as(
    world: SessionWorld, read: Read
) -> None:
    session_id = await world.opened()
    await _delivered(session_id)
    await until_commands_done(world, session_id, "input")
    assert read == [("reply", DEPLOYMENT_IDENTITY.principal), ("updates", DEPLOYMENT_IDENTITY.principal)]


async def test_a_turn_another_holder_takes_up_reads_the_account_it_was_started_as(
    world: SessionWorld, read: Read
) -> None:
    session_id = await world.opened()
    world.kind.hold_turn.clear()
    await _delivered(session_id)
    await world.until_turn_running(session_id, 1)
    await holder_lost(session_id)
    await _acted_as(session_id, "usr-carol")
    read.clear()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    world.kind.hold_turn.set()
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "input")
    assert set(read) == {("reply", "usr-carol"), ("updates", "usr-carol")}


async def test_an_engine_turn_s_final_sent_again_reads_the_account_the_turn_was_started_as(
    world: SessionWorld, read: Read
) -> None:
    session_id = await world.opened(keep_running=True)
    origin = SessionOrigin(record=SessionOriginRecord(kind="route", name="line"), key="alice").model_dump_json()
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET origin = %s::jsonb WHERE id = %s", (origin, session_id))
    await world.idle(session_id)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    assert read == [("reply", DEPLOYMENT_IDENTITY.principal)]
    await holder_lost(session_id)
    await _acted_as(session_id, "usr-carol")
    read.clear()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    await taken_by_the_next_holder(session_id)
    await until_commands_done(world, session_id, "engine_turn")
    assert set(read) == {("reply", "usr-carol")}
