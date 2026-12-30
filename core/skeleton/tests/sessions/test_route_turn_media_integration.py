"""The media a route's start program adds to a session's input, on a REAL Postgres and Redis.

A start program claims nothing: a media it adds is one a record holds, handed to the turn by its id and still that
record's — again on a later turn of another thread, past the upload's pending life and its first session's removal —
a record's written claim whose settle never ran settled at the admission. The pending upload of the
principal the turn runs as fails the turn ``start_program_failed`` before ``turn.started``, the upload left with no
claim and its horizon unmoved; another's or an expired upload fails it with the write's refusal. A holder lost during
the shaping leaves the next holder to shape the input again. One lost between its admission and the turn's start
fails the turn at its placement.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateContext, SubjectCandidates
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations.media_meta import InboundMediaMeta, InboundMediaMetaStore
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.interactions.media_claims import ClaimingKind, MediaClaimed, claim_media, settle_media_claim
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.input_binding import InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.inputs import input_of_turn
from tai42_skeleton.sessions.route_turn import RouteTurnOpening
from tai42_skeleton.settings.media_ingest import media_retention_settings

from .._fakes.settled_attaches import settled
from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    holder_lost,
    removed_by_the_retention,
    taken_by_the_next_holder,
    until_commands_done,
)

pytestmark = pytest.mark.integration

_NOTE = "note"
_PRINCIPAL = DEPLOYMENT_IDENTITY.principal or "deployment"
# A binding holding no update: the route shaped the input, so the input record keeps what it shaped.
_SHAPING = InputBinding(
    attaches=settled(StateBinding(states=[StateAttach(state="status")])),
    state_context=StateContext(
        door="channel:line",
        candidates=SubjectCandidates(target_kind="session", target_name="s-1"),
        thread="bridge:line:alice",
        turn_id="m-1",
    ),
)


class _Notes:
    """A neutral claiming record kind: the notes written, each naming its media."""

    def __init__(self) -> None:
        self.written: dict[str, set[str]] = {}

    async def names_media(self, record_id: str, media_id: str) -> bool:
        return media_id in self.written.get(record_id, set())


@pytest.fixture
def notes(media_store: InboundMediaMetaStore, monkeypatch: pytest.MonkeyPatch) -> _Notes:
    kind = _Notes()
    monkeypatch.setitem(
        media_claims._KINDS, _NOTE, ClaimingKind(name=_NOTE, names_media=kind.names_media, retention_seconds=None)
    )
    return kind


async def _pending_file(store: InboundMediaMetaStore, *, owner: str = _PRINCIPAL, life: float = 3600) -> str:
    """A pending file of ``owner``, uploaded through the media door ``life`` seconds before its horizon."""
    media_id = f"own-{uuid.uuid4().hex}"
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


async def _noted_file(store: InboundMediaMetaStore, notes: _Notes, *, settled: bool) -> str:
    """A file a note claimed and was written naming; its settle run where ``settled``."""
    media_id = await _pending_file(store)
    assert await claim_media(media_id, kind=_NOTE, record_id="n-1", principal=_PRINCIPAL) is MediaClaimed.MADE
    notes.written["n-1"] = {media_id}
    if settled:
        await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    return media_id


def _program_adds(world: SessionWorld, media_id: str) -> None:
    world.route_turns.admits = [media_id]
    world.route_turns.injected = ShapedInput(text="hi", attachments=[media_id])
    world.route_turns.binding = _SHAPING


async def _delivered(session_id: str, *, address: str = "alice") -> dict[str, Any]:
    reply_to = {"route": "line", "address": address, "message_id": "m-1", "inbound_kind": "message"}
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text="hi"), reply_to=reply_to)


async def _sent(session_id: str, media_id: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text="see the file", attachments=[media_id]))


async def _meta(store: InboundMediaMetaStore, media_id: str) -> InboundMediaMeta:
    meta = await store.get(media_id)
    assert meta is not None
    return meta


async def _turn_on(world: SessionWorld, replies: SentReplies, *, address: str = "alice") -> str:
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id, address=address)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")
    return session_id


async def _failed_with(world: SessionWorld, session_id: str) -> dict[str, Any]:
    assert world.kind.inputs == []
    (error,) = await world.events_named(session_id, "error")
    return error.data


async def test_the_owner_s_pending_upload_the_program_adds_fails_the_turn_and_is_left_for_the_owner_s_next_input(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _pending_file(media_store)
    horizon = await media_store.score(media_id)
    _program_adds(world, media_id)

    session_id = await _turn_on(world, replies)

    error = await _failed_with(world, session_id)
    assert error["code"] == "start_program_failed"
    assert error["message"].startswith(
        f"start_expr built an input the session does not take: media {media_id} is a pending upload no record holds: "
        "a start program and a state binding add only a media a record holds "
        "or an image an ask or a notification stored"
    )
    meta = await _meta(media_store, media_id)
    assert (meta.pending, meta.claims) == (True, ())
    assert await media_store.score(media_id) == horizon

    answer = await _sent(session_id, media_id)
    meta = await _meta(media_store, media_id)
    assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (False, "input", answer["input_id"])


@pytest.mark.parametrize("case", ["another principal's", "expired"])
async def test_another_s_or_an_expired_upload_the_program_adds_fails_the_turn_with_the_write_s_refusal(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore, case: str
) -> None:
    if case == "expired":
        media_id = await _pending_file(media_store, life=-1)
    else:
        media_id = await _pending_file(media_store, owner="someone-else")
    _program_adds(world, media_id)

    session_id = await _turn_on(world, replies)

    assert await _failed_with(world, session_id) == {
        "code": "start_program_failed",
        "message": f"start_expr built an input the session does not take: media {media_id} is unknown, expired or "
        "not yours",
        "fails_turn": True,
    }
    assert (await _meta(media_store, media_id)).claims == ()


async def test_a_media_a_neutral_record_holds_is_handed_again_on_another_thread_past_its_pending_life_and_first_session(
    world: SessionWorld,
    replies: SentReplies,
    media_store: InboundMediaMetaStore,
    notes: _Notes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MEDIA_INGEST_PENDING_TTL_SECONDS", "1")
    reset_all_settings()
    media_id = await _noted_file(media_store, notes, settled=True)
    pending_life_ends = time.time() + media_retention_settings().pending_ttl_seconds
    _program_adds(world, media_id)

    first = await _turn_on(world, replies)
    first_input = await input_of_turn(first, 1)
    await asyncio.sleep(max(0.0, pending_life_ends - time.time()))
    await removed_by_the_retention(world, first)
    second = await _turn_on(world, replies, address="bob")
    second_input = await input_of_turn(second, 1)

    assert [handed.attachments[0].path for handed in world.kind.inputs] == [".inbox/1/notes.txt"] * 2
    for written in (first_input, second_input):
        assert written is not None
        assert written.shaped is not None
        assert written.shaped.attachments == [media_id]
    meta = await _meta(media_store, media_id)
    assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (False, _NOTE, "n-1")
    assert await media_store.score(media_id) is None


async def test_a_media_whose_record_is_written_and_its_settle_skipped_is_settled_at_the_admission_and_handed(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore, notes: _Notes
) -> None:
    media_id = await _noted_file(media_store, notes, settled=False)
    _program_adds(world, media_id)

    await _turn_on(world, replies)

    assert [handed.attachments[0].path for handed in world.kind.inputs] == [".inbox/1/notes.txt"]
    meta = await _meta(media_store, media_id)
    assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (False, _NOTE, "n-1")


async def test_a_holder_lost_during_the_shaping_leaves_the_next_holder_to_shape_and_hand_the_held_media(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore, notes: _Notes
) -> None:
    media_id = await _noted_file(media_store, notes, settled=True)
    _program_adds(world, media_id)
    session_id = await world.opened()
    replies.session_id = session_id
    world.route_turns.hold_open.clear()
    world.route_turns.opening_reached.clear()
    delivering = asyncio.create_task(_delivered(session_id))
    await wait_reached(world.route_turns.opening_reached, "the route turn's opening")
    _, task = _HOLDERS[session_id]
    await holder_lost(session_id)
    # Parked in its shaping, the holder cannot end between its acts: past the stop bound its task is cancelled.
    assert task.cancelled()
    assert "turn.started" not in await world.event_names(session_id)

    world.route_turns.hold_open.set()
    await taken_by_the_next_holder(session_id)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")
    await delivering

    assert [handed.attachments[0].path for handed in world.kind.inputs] == [".inbox/1/notes.txt"]
    assert (await _meta(media_store, media_id)).bound_record_id == "n-1"


async def test_a_media_lost_between_its_admission_and_its_turn_s_start_fails_the_turn_at_its_placement(
    world: SessionWorld,
    replies: SentReplies,
    media_store: InboundMediaMetaStore,
    notes: _Notes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_id = await _noted_file(media_store, notes, settled=True)
    _program_adds(world, media_id)
    opens = world.route_turns.open

    async def opened_then_lost(opening: RouteTurnOpening) -> Any:
        opened = await opens(opening)
        await media_store.delete(media_id)
        return opened

    monkeypatch.setattr(world.route_turns, "open", opened_then_lost)

    session_id = await _turn_on(world, replies)

    assert await _failed_with(world, session_id) == {
        "code": "turn_failed",
        "message": "stored media not found",
        "fails_turn": True,
    }
