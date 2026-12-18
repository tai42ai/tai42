"""The hand-over to a session or an agent target, called by a record kind of these tests' own, on a REAL Postgres.

A fire at a ``session`` target is one input of the session it names, at an ``agent`` target one of the session the
map gives the record's key, opened on the key's first fire. The input carries the fire's door and key, no reply
address, and the shaped input and the binding the fire built, written at the enqueue; its turn is handed that input
and applies the binding's updates at its end. A fire handed over again delivers the input it delivered, and an agent
target whose session ended between its look-up and the write is looked up once more.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from tai42_contract.agent_kinds import UnseenLine
from tai42_contract.doors import DoorDeclaration
from tai42_contract.sessions import HandedInput, SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateUpdate, SubjectCandidates
from tai42_kit.utils.state_context import state_context
from tests._held_door import held_door

from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions.hand_over import (
    AgentTarget,
    SessionHandOver,
    SessionTarget,
    hand_over,
)
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.operations.sessions.session_open import record_key_session_opened
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.inputs import read_input

from .conftest import SessionWorld

pytestmark = pytest.mark.integration

# The door a fire of the tests' own record kind enters by.
_BEACON_DOOR = DoorDeclaration(name="beacon", identity="record", thread="one-shot", owner="tests.beacon")

_FIRE = StateContext(door="beacon", candidates=None, thread=None)

_SHAPED = ShapedInput(text="the beacon fired", unseen=[ShapedLine(role="user", content="before the fire")])

_BINDING = InputBinding(
    state_binding=StateBinding(states=[StateAttach(state="status", updates=[StateUpdate(template_jq="mark")])]),
    state_context=StateContext(
        door="beacon", candidates=SubjectCandidates(target_kind="session", target_name="s-1"), thread=None
    ),
)


@pytest.fixture(autouse=True)
def beacon_door() -> Iterator[None]:
    with held_door(_BEACON_DOOR):
        yield


def _fire_id() -> str:
    return str(uuid.uuid4())


def _beacon_claim(key: str) -> RecordKeyClaim:
    return RecordKeyClaim(kind="hook", name="beacon", key=key)


async def _fired(target: SessionTarget | AgentTarget, input_id: str) -> HandedInput:
    """One fire of the beacon: its shaped input and binding handed over to ``target`` under the beacon's door."""
    with state_context(_FIRE):
        handed = await hand_over(
            SessionHandOver(
                target=target, input_id=input_id, body=SessionInput(text=_SHAPED.text), shaped=_SHAPED, binding=_BINDING
            )
        )
    assert isinstance(handed, HandedInput)
    return handed


async def test_a_fire_at_a_session_is_one_input_with_its_door_and_the_shaped_input_and_binding_it_built(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()

    handed = await _fired(SessionTarget(session_id), _fire_id())
    await world.until_event(session_id, "turn.ended")

    assert handed.session_id == session_id
    row = await read_input(handed.input_id)
    assert (row.session_id, row.door, row.reply_to, row.text) == (session_id, "beacon", None, "the beacon fired")
    assert (row.shaped, row.binding, row.turn) == (_SHAPED, _BINDING, 1)
    (given,) = world.kind.inputs
    assert (given.text, given.unseen) == ("the beacon fired", [UnseenLine(role="user", content="before the fire")])
    assert world.route_turns.applied == [
        (BoundInput(_BINDING, _SHAPED), "echo: the beacon fired", handed.input_id, False)
    ]


async def test_a_fire_at_an_agent_goes_to_the_session_the_record_s_key_opened(world: SessionWorld) -> None:
    first = await _fired(AgentTarget(world.agent, _beacon_claim("k-1")), _fire_id())
    second = await _fired(AgentTarget(world.agent, _beacon_claim("k-1")), _fire_id())

    assert first.session_id == second.session_id
    await world.until_event(first.session_id, "turn.ended", count=2)
    assert [event.data["door"] for event in await world.events_named(first.session_id, "input.received")] == [
        "beacon",
        "beacon",
    ]


async def test_a_fire_handed_over_again_delivers_the_input_it_delivered(world: SessionWorld) -> None:
    session_id = await world.opened()
    input_id = _fire_id()

    first = await _fired(SessionTarget(session_id), input_id)
    await world.until_event(session_id, "turn.ended")
    again = await _fired(SessionTarget(session_id), input_id)

    assert again == HandedInput(session_id=session_id, input_id=input_id, turn=1)
    assert first.input_id == input_id
    assert len(await world.events_named(session_id, "input.received")) == 1


async def test_an_agent_target_whose_session_ended_after_its_look_up_is_looked_up_once_more(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = _beacon_claim("k-2")
    ended = await record_key_session_opened(world.agent, claim)
    await world.until_event(ended, "session.opened")
    looked_up: list[str] = []

    async def stale_first(agent: str, looked: RecordKeyClaim) -> str:
        session_id = ended if not looked_up else await record_key_session_opened(agent, looked)
        looked_up.append(session_id)
        return session_id

    monkeypatch.setattr(hand_over_module, "record_key_session_opened", stale_first)
    await close_session(ended)
    await world.until_event(ended, "session.closed")

    handed = await _fired(AgentTarget(world.agent, claim), _fire_id())

    assert looked_up == [ended, handed.session_id]
    assert handed.session_id != ended
