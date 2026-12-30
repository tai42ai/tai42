"""The hand-over to a session or an agent target, called by a record kind of these tests' own, on a REAL Postgres.

A fire at a ``session`` target is one input of the session it names, at an ``agent`` target one of the session the
map gives the record's key, opened on the key's first fire. The input carries the fire's door and key, no reply
address, and the shaped input and the binding the fire built, written at the enqueue; its turn is handed that input
and applies the binding's updates at its end. A fire handed over again delivers the input it delivered, and an agent
target whose session ended between its look-up and the write is looked up once more. An input the session would refuse
opens no session.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import pytest
from tai42_contract.agent_kinds import UnseenLine
from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions import MediaKind
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.sessions import EMPTY_INPUT_REFUSAL, HandedInput, SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateContext, StateUpdate, SubjectCandidates
from tai42_kit.utils.state_context import state_context
from tests._held_door import held_door

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.interactions import hand_over as hand_over_module
from tai42_skeleton.interactions.hand_over import (
    AgentTarget,
    SessionHandOver,
    SessionTarget,
    hand_over,
)
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import close_session
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.operations.sessions.session_open import record_key_session_opened
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.inputs import read_input
from tai42_skeleton.sessions.store import count_open_sessions_of_agent
from tai42_skeleton.sessions.template_store import agent_template_store

from .._fakes.settled_attaches import settled
from .conftest import SessionWorld

pytestmark = pytest.mark.integration

# The door a fire of the tests' own record kind enters by.
_BEACON_DOOR = DoorDeclaration(name="beacon", identity="record", thread="one-shot", owner="tests.beacon")

_FIRE = StateContext(door="beacon", candidates=None, thread=None)

_SHAPED = ShapedInput(text="the beacon fired", unseen=[ShapedLine(role="user", content="before the fire")])

_BINDING = InputBinding(
    attaches=settled(StateBinding(states=[StateAttach(state="status", updates=[StateUpdate(template_jq="mark")])])),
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


@pytest.mark.parametrize("claim", [_beacon_claim("k-3"), None], ids=["the key's session", "one for the fire"])
async def test_a_fire_at_an_agent_no_template_stands_under_reads_it_deleted(
    world: SessionWorld, claim: RecordKeyClaim | None
) -> None:
    with pytest.raises(HeldNameGoneError, match=r"^agent helper does not exist \(deleted\)$"):
        await _fired(AgentTarget("helper", claim), _fire_id())


async def test_a_fire_at_an_agent_deleted_since_its_key_s_session_opened_reads_it_deleted(world: SessionWorld) -> None:
    claim = _beacon_claim("k-4")
    first = await _fired(AgentTarget(world.agent, claim), _fire_id())
    await world.until_event(first.session_id, "turn.ended")
    await agent_template_store().soft_delete(world.agent)

    with pytest.raises(HeldNameGoneError, match=rf"^agent {world.agent} does not exist \(deleted\)$"):
        await _fired(AgentTarget(world.agent, claim), _fire_id())


async def test_a_fire_at_a_session_no_record_stands_under_reads_it_deleted(world: SessionWorld) -> None:
    gone = str(uuid.uuid4())
    with pytest.raises(HeldNameGoneError, match=rf"^session {gone} does not exist \(deleted\)$"):
        await _fired(SessionTarget(gone), _fire_id())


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


async def _upload(store: InboundMediaMetaStore, *, kind: MediaKind, life: float) -> str:
    """A pending upload of the deployment's principal, ``life`` seconds before its horizon."""
    media_id = uuid.uuid4().hex + uuid.uuid4().hex[:11]
    await store.put(
        media_id,
        mime="image/png" if kind is MediaKind.IMAGE else "text/plain",
        size=5,
        sha256="abc",
        filename="upload",
        kind=kind,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + life,
        owner_principal=DEPLOYMENT_IDENTITY.principal or "deployment",
    )
    return media_id


async def _handed(target: AgentTarget, body: SessionInput) -> HandedInput:
    with state_context(_FIRE):
        return await hand_over(SessionHandOver(target=target, input_id=_fire_id(), body=body))


@pytest.mark.parametrize("keyed", [True, False], ids=["the key's session", "a session of its own"])
async def test_an_input_that_would_be_refused_leaves_no_session(
    world: SessionWorld, media_store: InboundMediaMetaStore, keyed: bool
) -> None:
    target = AgentTarget(world.agent, _beacon_claim("k-refused") if keyed else None)
    gone = await _upload(media_store, kind=MediaKind.DOCUMENT, life=-1)
    picture = await _upload(media_store, kind=MediaKind.IMAGE, life=3600)

    for body, refusal in (
        (SessionInput(text=""), f"^{EMPTY_INPUT_REFUSAL}$"),
        (SessionInput(text="see", attachments=[gone]), rf"^media {gone} is unknown, expired or not yours$"),
        (SessionInput(text="see", attachments=[picture]), r"^kind \S+ accepts no images$"),
    ):
        with pytest.raises(BadRequestError, match=refusal):
            await _handed(target, body)
        assert await count_open_sessions_of_agent(world.agent) == 0


async def test_an_input_with_a_file_opens_a_session_that_owns_the_file(
    world: SessionWorld, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _upload(media_store, kind=MediaKind.DOCUMENT, life=3600)

    handed = await _handed(AgentTarget(world.agent, None), SessionInput(text="see", attachments=[media_id]))

    owned = await media_store.get(media_id)
    assert owned is not None
    assert (owned.pending, owned.bound_record_kind, owned.bound_record_id) == (False, "input", handed.input_id)
