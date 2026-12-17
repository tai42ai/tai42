"""The media a route's start program adds to a session's input, on a REAL Postgres and Redis.

A media the program adds is owned by the input once its turn's ``turn.started`` holds the shaped input: the session's
removal makes it due for the retention reaper as it does the input's sent ones. One the turn does not start on — the
opening failed, the binding dropped it, or the input was dropped before its ``turn.started`` — stays its principal's
pending file; one lost between its admission and that write fails the turn before its kind.

They run on the live backends of the harness in ``conftest.py``.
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
from tai42_kit.time_testing import wait_reached
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMeta, InboundMediaMetaStore
from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.actor import inbox
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS
from tai42_skeleton.sessions.input_binding import InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput
from tai42_skeleton.sessions.route_turn import RouteTurnOpening, StartProgramError
from tai42_skeleton.sessions.store import read_record

from .conftest import (
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    conversations_on_the_real_redis,
    hold_ended,
    moment_past,
    until_commands_done,
    walked,
)

pytestmark = pytest.mark.integration

_REPLY_TO = {"route": "line", "address": "alice", "message_id": "m-1"}

# A binding holding no update: the route shaped the input, so the input record keeps what it shaped.
_SHAPING = InputBinding(
    state_binding=StateBinding(states=[StateAttach(state="status")]),
    state_context=StateContext(
        door="channel:line",
        candidates=SubjectCandidates(target_kind="session", target_name="s-1"),
        thread="bridge:line:alice",
        turn_id="m-1",
    ),
)


@pytest.fixture
def media_store(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> InboundMediaMetaStore:
    """The media door's metadata store on the live Redis of these tests, the input kind's reader registered; every
    media's bytes served from memory."""
    conversations_on_the_real_redis(monkeypatch)
    register_platform_claiming_kinds()

    async def served(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        return ServedMediaRecord(
            mime="text/plain", data=b"notes", kind=MediaKind.DOCUMENT, filename="notes.txt", expires_in=60
        )

    monkeypatch.setattr(inbox, "load_served_media", served)
    return get_conversations_manager().media_meta


async def _owner_s_pending_file(store: InboundMediaMetaStore) -> str:
    """A pending file of the session's owner, uploaded through the media door an hour before its horizon."""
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
        expiry_at=time.time() + 3600,
        owner_principal=DEPLOYMENT_IDENTITY.principal,
    )
    return media_id


def _program_adds(world: SessionWorld, media_id: str) -> None:
    world.route_turns.admits = [media_id]
    world.route_turns.injected = ShapedInput(text="hi", attachments=[media_id])
    world.route_turns.binding = _SHAPING


async def _delivered(session_id: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text="hi"), reply_to=_REPLY_TO)


async def _meta(store: InboundMediaMetaStore, media_id: str) -> InboundMediaMeta:
    meta = await store.get(media_id)
    assert meta is not None
    return meta


async def _still_pending(store: InboundMediaMetaStore, media_id: str) -> None:
    meta = await _meta(store, media_id)
    score = await store.score(media_id)
    assert (meta.pending, meta.bound_record_id) == (True, None)
    assert score is not None
    assert score > time.time()


async def _removed(world: SessionWorld, session_id: str) -> None:
    """Expire the released session, then walk it past its ``removal_at`` to its removal's end."""
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    await walked(session_id)
    assert await hold_ended(_HOLDERS[session_id][1]) is None
    assert await read_record(session_id) is None


async def test_a_media_the_start_program_adds_is_made_due_by_the_session_s_removal(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _owner_s_pending_file(media_store)
    _program_adds(world, media_id)
    session_id = await world.opened()
    replies.session_id = session_id
    answer = await _delivered(session_id)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    meta = await _meta(media_store, media_id)
    assert (meta.pending, meta.bound_record_id) == (False, answer["input_id"])
    assert await media_store.score(media_id) is None
    assert [handed.attachments[0].path for handed in world.kind.inputs] == [".inbox/1/notes.txt"]

    await _removed(world, session_id)

    score = await media_store.score(media_id)
    assert score is not None
    assert score <= time.time()


async def test_a_media_of_an_opening_that_then_fails_stays_pending(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _owner_s_pending_file(media_store)
    _program_adds(world, media_id)
    world.route_turns.open_raises = StartProgramError("start_expr error: boom")
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert world.kind.inputs == []
    await _still_pending(media_store, media_id)


async def test_a_media_of_an_input_dropped_before_its_turn_starts_stays_pending(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _owner_s_pending_file(media_store)
    _program_adds(world, media_id)
    session_id = await world.opened()
    replies.session_id = session_id
    world.route_turns.hold_open.clear()
    world.route_turns.opening_reached.clear()
    delivering = asyncio.create_task(_delivered(session_id))
    await wait_reached(world.route_turns.opening_reached, "the route turn's opening")
    await moment_past(session_id, "expires_at")
    world.route_turns.hold_open.set()
    await delivering
    (dropped,) = await world.until_event(session_id, "input.dropped")
    await until_commands_done(world, session_id, "input")

    assert dropped.data["cause"] == "expired"
    assert world.kind.inputs == []
    await _still_pending(media_store, media_id)


async def test_a_media_the_start_program_adds_that_the_binding_drops_is_never_bound_to_the_input(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore
) -> None:
    media_id = await _owner_s_pending_file(media_store)
    _program_adds(world, media_id)
    world.route_turns.injected = ShapedInput(text="hi")
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert [handed.attachments for handed in world.kind.inputs] == [[]]
    await _still_pending(media_store, media_id)


async def test_a_media_lost_between_its_admission_and_its_turn_s_start_fails_the_turn_before_its_kind(
    world: SessionWorld, replies: SentReplies, media_store: InboundMediaMetaStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    media_id = await _owner_s_pending_file(media_store)
    _program_adds(world, media_id)
    opens = world.route_turns.open

    async def opened_then_lost(opening: RouteTurnOpening) -> Any:
        opened = await opens(opening)
        await media_store.delete(media_id)
        return opened

    monkeypatch.setattr(world.route_turns, "open", opened_then_lost)
    session_id = await world.opened()
    replies.session_id = session_id
    await _delivered(session_id)
    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")

    assert world.kind.inputs == []
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_failed", "message": f"media {media_id} is unknown, expired or not yours"}
