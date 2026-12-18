"""A record's fire at a session or an agent, through the app's hand-over of a record's input, on a REAL Postgres.

The fire's default input is the input where no program built one, its record storing no shaped input; a program's
output is the whole input, stored as the shaped input. An agent target's fire carrying an origin goes to the session
the map gives the record's key, which records that origin; one carrying none opens a session of its own, with a null
origin and no map entry. A fire handed over again delivers the input it delivered. A stored record's fire holds the
media the record holds by its id whoever runs it, at every fire, leaving them the record's; a start program adding the
owner's pending upload fails the fire before the hand-over, no session opened and no input written, the upload left as
it was. A run-once program keeps the upload its create's input names, claimed by the fire's input. A stored input
naming an expired media is refused on ``input``, its other media claimed by none; an edit so refused leaves the
record's earlier media bound. A run-once schedule's fire at an agent is the caller's own input at the schedules door,
in a session of its own with no origin.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import pytest
from tai42_contract.doors import DoorDeclaration
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import (
    HandedInput,
    RecordInputFire,
    SessionInput,
    SessionOrigin,
    SessionOriginRecord,
)
from tai42_contract.states import StateContext
from tai42_kit.interactions.start_program import StartProgramError
from tai42_kit.utils.state_context import state_context
from tests._held_door import held_door

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore, MediaClaim
from tai42_skeleton.interactions.media_claims import MediaClaimed, claim_media, settle_media_claim
from tai42_skeleton.interactions.record_input import hand_over_record_input
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.record_target import record_input_written
from tai42_skeleton.operations.sessions.session_map import map_entry
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import find_input, read_input, release_input_media
from tai42_skeleton.sessions.store import read_record

from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_DOOR = DoorDeclaration(name="beacon", identity="record", thread="session", owner="tests.beacon")

_FIRE = StateContext(door="beacon", candidates=None, thread=None)

_DEFAULT = SessionInput(text="the beacon fired")


@pytest.fixture(autouse=True)
def beacon_door() -> Iterator[None]:
    with held_door(_DOOR):
        yield


def _fire(target_kind: str, target_name: str, **fields: object) -> RecordInputFire:
    return RecordInputFire.model_validate(
        {
            "target_kind": target_kind,
            "target_name": target_name,
            "input_id": str(uuid.uuid4()),
            "default_input": _DEFAULT,
            "origin": None,
            **fields,
        }
    )


async def _handed(fire: RecordInputFire) -> HandedInput:
    with state_context(_FIRE):
        return await hand_over_record_input(fire)


async def test_a_fire_with_no_program_delivers_its_default_input_and_stores_no_shaped_input(
    world: SessionWorld,
) -> None:
    session_id = await world.opened()

    handed = await _handed(_fire("session", session_id))
    await world.until_event(session_id, "turn.ended")

    row = await read_input(handed.input_id)
    assert (row.session_id, row.door, row.reply_to, row.text) == (session_id, "beacon", None, "the beacon fired")
    assert (row.shaped, row.binding) == (None, None)
    (given,) = world.kind.inputs
    assert given.text == "the beacon fired"


async def test_a_program_s_output_is_the_whole_input_stored_as_the_shaped_input(world: SessionWorld) -> None:
    session_id = await world.opened()

    handed = await _handed(_fire("session", session_id, built={"text": "built by the program"}))
    await world.until_event(session_id, "turn.ended")

    row = await read_input(handed.input_id)
    assert row.text == "built by the program"
    assert row.shaped == ShapedInput(text="built by the program")
    (given,) = world.kind.inputs
    assert given.text == "built by the program"


async def test_an_agent_fire_with_an_origin_goes_to_the_session_its_key_maps_to_which_records_the_origin(
    world: SessionWorld,
) -> None:
    origin = SessionOrigin(record=SessionOriginRecord(kind="hook", name="beacon"), key="k-1")

    first = await _handed(_fire("agent", world.agent, origin=origin))
    second = await _handed(_fire("agent", world.agent, origin=origin))

    assert first.session_id == second.session_id
    assert await map_entry("hook", "beacon", "k-1") == first.session_id
    record = await read_record(first.session_id)
    assert record is not None
    assert record.origin == origin


async def test_an_agent_fire_with_no_origin_opens_a_session_of_its_own_with_no_origin_and_no_map_entry(
    world: SessionWorld,
) -> None:
    first = await _handed(_fire("agent", world.agent))
    second = await _handed(_fire("agent", world.agent))

    assert first.session_id != second.session_id
    record = await read_record(first.session_id)
    assert record is not None
    assert record.origin is None
    await world.until_event(first.session_id, "turn.ended")
    assert (await read_input(first.input_id)).text == "the beacon fired"


async def test_a_fire_handed_over_again_delivers_the_input_it_delivered(world: SessionWorld) -> None:
    session_id = await world.opened()
    fire = _fire("session", session_id)

    first = await _handed(fire)
    await world.until_event(session_id, "turn.ended")
    again = await _handed(fire)

    assert again == HandedInput(session_id=session_id, input_id=first.input_id, turn=1)
    assert len(await world.events_named(session_id, "input.received")) == 1


_BEACON = SessionOrigin(record=SessionOriginRecord(kind="hook", name="beacon"), key="beacon")
_PRINCIPAL = DEPLOYMENT_IDENTITY.principal or "deployment"
_PENDING_UPLOAD = (
    "is a pending upload no record holds: a start program and a state binding add only a media a record holds"
)


async def _upload(store: InboundMediaMetaStore, *, owner: str = _PRINCIPAL, life: float = 3600) -> str:
    """A pending file of ``owner``, uploaded through the media door ``life`` seconds before its horizon."""
    media_id = f"up-{uuid.uuid4().hex}"
    await store.put(
        media_id,
        mime="text/plain",
        size=5,
        sha256="abc",
        filename="notes.txt",
        kind=MediaKind.DOCUMENT,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + life,
        owner_principal=owner,
    )
    return media_id


async def _owner(store: InboundMediaMetaStore, media_id: str) -> tuple[bool, str | None, str | None]:
    meta = await store.get(media_id)
    assert meta is not None
    return meta.pending, meta.bound_record_kind, meta.bound_record_id


async def _held_by_the_hook(store: InboundMediaMetaStore) -> str:
    """A file another principal uploaded, which the hook ``beacon``'s create claimed and settled."""
    media_id = await _upload(store, owner="alice")
    assert await claim_media(media_id, kind="hook", record_id="beacon", principal="alice") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind="hook", record_id="beacon")
    return media_id


async def test_every_fire_of_a_record_holds_its_media_by_id_past_the_first_input_s_end_whoever_runs_it(
    world: SessionWorld, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _held_by_the_hook(media_store)
    session_id = await world.opened()
    held = SessionInput(text="the beacon fired", attachments=[media_id])

    first = await _handed(_fire("session", session_id, origin=_BEACON, default_input=held))
    await world.until_event(session_id, "turn.ended")
    await release_input_media(first.input_id, [media_id])
    second = await _handed(_fire("session", session_id, origin=_BEACON, default_input=held))
    await world.until_event(session_id, "turn.ended", count=2)

    for handed in (first, second):
        assert (await read_input(handed.input_id)).attachments == [media_id]
    assert await _owner(media_store, media_id) == (False, "hook", "beacon")
    assert [given.attachments[0].path for given in world.kind.inputs] == [".inbox/1/notes.txt", ".inbox/2/notes.txt"]


@pytest.mark.parametrize("built", ["attachments", "unseen"])
async def test_a_record_s_program_adding_the_owner_s_pending_upload_fails_the_fire_before_the_hand_over(
    world: SessionWorld, media_store: InboundMediaMetaStore, built: str
) -> None:
    media_id = await _upload(media_store)
    horizon = await media_store.score(media_id)
    fire = _fire(
        "agent",
        world.agent,
        origin=_BEACON,
        built={"text": "see", "attachments": [media_id]}
        if built == "attachments"
        else {"text": "see", "unseen": [{"role": "user", "content": "a file", "attachments": [media_id]}]},
    )

    with pytest.raises(StartProgramError) as failed:
        await _handed(fire)

    assert f"media {media_id} {_PENDING_UPLOAD}" in str(failed.value)
    assert await map_entry("hook", "beacon", "beacon") is None
    assert await find_input(fire.input_id) is None
    meta = await media_store.get(media_id)
    assert meta is not None
    assert (meta.pending, meta.claims, await media_store.score(media_id)) == (True, (), horizon)


async def test_a_run_once_program_keeps_the_upload_its_create_s_input_names_claimed_by_the_fire_s_input(
    world: SessionWorld, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _upload(media_store)
    session_id = await world.opened()
    created = SessionInput(text="once now", attachments=[media_id])

    handed = await _handed(
        _fire("session", session_id, default_input=created, built={"text": "kept", "attachments": [media_id]})
    )
    await world.until_event(session_id, "turn.ended")

    assert await _owner(media_store, media_id) == (False, "input", handed.input_id)


async def test_a_stored_input_naming_an_expired_media_is_refused_and_an_edit_leaves_the_earlier_media_bound(
    world: SessionWorld, media_store: InboundMediaMetaStore
) -> None:
    session_id = await world.opened()
    a, b = await _upload(media_store), await _upload(media_store, life=-1)

    async def written(stored: list[str], held: list[str]) -> None:
        async with record_input_written(
            "hook",
            "beacon",
            "session",
            session_id,
            SessionInput(text="hi", attachments=stored),
            owner=_PRINCIPAL,
            held=held,
        ):
            pass

    with pytest.raises(BadRequestError) as refused:
        await written([a, b], [])
    assert (refused.value.message, refused.value.extra["field"]) == (
        f"media {b} is unknown, expired or not yours",
        "input",
    )
    assert await _owner(media_store, a) == (True, None, None)
    assert (await media_store.get(a)).claims == ()  # type: ignore[union-attr]

    await written([a], [])
    assert await _owner(media_store, a) == (False, "hook", "beacon")

    with pytest.raises(BadRequestError, match=rf"^media {b} is unknown, expired or not yours$"):
        await written([a, b], [a])
    assert await _owner(media_store, a) == (False, "hook", "beacon")


@pytest.mark.parametrize("ending", ["refused", "failed"])
async def test_a_write_not_written_leaves_the_claim_its_record_s_written_unsettled_definition_made(
    world: SessionWorld, media_store: InboundMediaMetaStore, ending: str
) -> None:
    session_id = await world.opened()
    a, b = await _upload(media_store), await _upload(media_store, life=-1)
    assert await claim_media(a, kind="hook", record_id="beacon", principal=_PRINCIPAL) is MediaClaimed.MADE
    stored = [a, b] if ending == "refused" else [a]

    with pytest.raises((BadRequestError, ConnectionError)):
        async with record_input_written(
            "hook",
            "beacon",
            "session",
            session_id,
            SessionInput(text="hi", attachments=stored),
            owner=_PRINCIPAL,
            held=[],
        ):
            raise ConnectionError("the backend went away")

    assert (await media_store.get(a)).claims == (MediaClaim(kind="hook", record_id="beacon"),)  # type: ignore[union-attr]


async def test_a_run_once_schedule_at_an_agent_is_the_caller_s_input_at_its_door_with_no_origin(
    world: SessionWorld,
) -> None:
    from tai42_skeleton.operations.schedule_inputs import create_input_schedule
    from tai42_skeleton.routers.schedules import API_SCHEDULES_DOOR

    with (
        held_door(API_SCHEDULES_DOOR),
        state_context(StateContext(door=API_SCHEDULES_DOOR.name, candidates=None, thread=None)),
    ):
        handed = await create_input_schedule(
            "agent",
            world.agent,
            SessionInput(text="once now"),
            cadence=None,
            schedule_name=None,
            runs_as=None,
            subject=None,
            state_binding=None,
            contract=None,
        )
    await world.until_event(handed["session_id"], "turn.ended")

    row = await read_input(handed["input_id"])
    assert (row.door, row.key, row.reply_to, row.text) == ("api:schedules", None, None, "once now")
    record = await read_record(handed["session_id"])
    assert record is not None
    assert record.origin is None
