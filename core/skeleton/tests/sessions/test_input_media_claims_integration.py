"""The input seam's media taken by the claim rule, on a REAL Postgres and Redis.

A pending upload of the caller an input names is claimed in its write and owned by the first input whose claim
settles; a media a record owns stays that record's, the input holding its id; any other id refuses the input. The
input's reader answers over the input's own ``attachments``, so a written input's unsettled claim is settled where
the ingest next meets the media.

They run on the live backends of the harness in ``conftest.py``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
import uuid
from typing import Any

import pytest
from tai42_contract.interactions import MediaKind
from tai42_contract.sessions import SessionInput
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app import instance
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.conversations import media_reaper
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.interactions import media_claims, record_media_claims
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions.inputs import INPUT_MEDIA_KIND, input_names_media, release_input_media
from tai42_skeleton.states.context import state_context

from .._fakes.listing import keys_under
from .._fakes.template_holders import fresh_referees
from .conftest import SESSIONS_DOOR, SessionWorld, conversations_on_the_real_redis, until_commands_done

pytestmark = pytest.mark.integration

_PRINCIPAL = DEPLOYMENT_IDENTITY.principal or "deployment"


class _Blobs:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def load_bytes(self, path: str) -> bytes:
        if path not in self.blobs:
            raise FileNotFoundError(path)
        return self.blobs[path]

    async def delete(self, path: str) -> None:
        if path not in self.blobs:
            raise FileNotFoundError(path)
        del self.blobs[path]

    async def list(self, directory: str | None = None) -> list[str]:
        return keys_under(self.blobs, directory)


@pytest.fixture
def blobs(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> _Blobs:
    stored = _Blobs()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", stored)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    fresh_referees(monkeypatch)
    return stored


@pytest.fixture
def media_store(world: SessionWorld, blobs: _Blobs, monkeypatch: pytest.MonkeyPatch) -> InboundMediaMetaStore:
    """The media door's metadata store on the live Redis of these tests, the input kind's reader registered."""
    conversations_on_the_real_redis(monkeypatch)
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    return get_conversations_manager().media_meta


async def _upload(store: InboundMediaMetaStore, blobs: _Blobs, *, owner: str = _PRINCIPAL, life: float = 3600) -> str:
    """A pending file of ``owner`` uploaded through the media door, ``life`` seconds before its horizon."""
    media_id = uuid.uuid4().hex + uuid.uuid4().hex[:11]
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
    blobs.blobs[f"inbound-media/{media_id}"] = b"notes"
    return media_id


async def _sent(session_id: str, *attachments: str) -> dict[str, Any]:
    with state_context(SESSIONS_DOOR):
        return await deliver_input(session_id, SessionInput(text="see the file", attachments=list(attachments)))


async def _owner(store: InboundMediaMetaStore, media_id: str) -> tuple[bool, str | None, str | None]:
    meta = await store.get(media_id)
    assert meta is not None
    return meta.pending, meta.bound_record_kind, meta.bound_record_id


async def test_an_input_naming_an_expired_upload_is_refused_and_its_other_upload_is_taken_by_the_next_input(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs
) -> None:
    session_id = await world.opened()
    a = await _upload(media_store, blobs)
    b = await _upload(media_store, blobs, life=-1)

    with pytest.raises(BadRequestError, match=rf"^media {b} is unknown, expired or not yours$"):
        await _sent(session_id, a, b)
    assert await _owner(media_store, a) == (True, None, None)
    assert (await media_store.get(a)).claims == ()  # type: ignore[union-attr]

    answer = await _sent(session_id, a)
    assert await _owner(media_store, a) == (False, "input", answer["input_id"])
    assert await media_store.score(a) is None


async def test_an_input_naming_a_media_another_input_owns_holds_its_id_and_the_media_stays_the_first_s(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs
) -> None:
    first_session = await world.opened()
    media_id = await _upload(media_store, blobs)
    first = await _sent(first_session, media_id)
    second_session = await world.opened()
    second = await _sent(second_session, media_id)

    assert await _owner(media_store, media_id) == (False, "input", first["input_id"])
    await release_input_media(second["input_id"], [media_id])
    assert await media_store.score(media_id) is None
    await release_input_media(first["input_id"], [media_id])
    score = await media_store.score(media_id)
    assert score is not None
    assert score <= time.time()


async def test_an_input_naming_another_principal_s_upload_is_refused(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs
) -> None:
    session_id = await world.opened()
    media_id = await _upload(media_store, blobs, owner="bob")
    with pytest.raises(BadRequestError, match=rf"^media {media_id} is unknown, expired or not yours$"):
        await _sent(session_id, media_id)
    assert await _owner(media_store, media_id) == (True, None, None)


async def test_two_inputs_naming_one_upload_at_once_are_both_written_the_first_settled_owning_it(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    media_id = await _upload(media_store, blobs)
    both_claimed = asyncio.Barrier(2)
    claim = record_media_claims.claim_media

    async def claimed_together(media: str, **kwargs: Any) -> media_claims.MediaClaimed:
        taken = await claim(media, **kwargs)
        await asyncio.wait_for(both_claimed.wait(), WAIT_TIMEOUT_S)
        return taken

    monkeypatch.setattr(record_media_claims, "claim_media", claimed_together)
    first, second = await asyncio.gather(_sent(session_id, media_id), _sent(session_id, media_id))

    owner = await _owner(media_store, media_id)
    assert owner[:2] == (False, "input")
    assert owner[2] in {first["input_id"], second["input_id"]}
    for answer in (first, second):
        assert await input_names_media(answer["input_id"], media_id)


async def test_a_retry_naming_the_upload_a_lost_settle_still_claims_finds_it_owned_by_the_written_input(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened()
    media_id = await _upload(media_store, blobs)
    settle = record_media_claims.settle_media_claim

    async def lost(media: str, **kwargs: Any) -> None:
        raise ConnectionError("the worker is gone")

    monkeypatch.setattr(record_media_claims, "settle_media_claim", lost)
    written = await _sent(session_id, media_id)
    assert await _owner(media_store, media_id) == (True, None, None)

    monkeypatch.setattr(record_media_claims, "settle_media_claim", settle)
    retry = await _sent(session_id, media_id)
    assert await _owner(media_store, media_id) == (False, "input", written["input_id"])
    assert await input_names_media(retry["input_id"], media_id)


async def test_a_retry_naming_the_upload_a_lost_write_still_claims_is_written_and_owns_it(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs
) -> None:
    session_id = await world.opened()
    media_id = await _upload(media_store, blobs)
    lost_input = str(uuid.uuid4())
    assert (
        await media_claims.claim_media(media_id, kind=INPUT_MEDIA_KIND, record_id=lost_input, principal=_PRINCIPAL)
        is media_claims.MediaClaimed.MADE
    )
    reader = media_claims._KINDS[INPUT_MEDIA_KIND]
    asked: list[tuple[str, bool]] = []

    async def names_media(record_id: str, media: str) -> bool:
        names = await reader.names_media(record_id, media)
        asked.append((record_id, names))
        return names

    media_claims.register_claiming_kind(dataclasses.replace(reader, names_media=names_media))
    retry = await _sent(session_id, media_id)

    assert asked[0] == (lost_input, False)
    assert await _owner(media_store, media_id) == (False, "input", retry["input_id"])
    assert (await media_store.get(media_id)).claims == ()  # type: ignore[union-attr]
    assert await media_store.score(media_id) is None


async def test_the_input_s_reader_answers_over_its_own_attachments(
    world: SessionWorld, media_store: InboundMediaMetaStore, blobs: _Blobs
) -> None:
    session_id = await world.opened()
    named, other = await _upload(media_store, blobs), await _upload(media_store, blobs)
    answer = await _sent(session_id, named)
    assert await input_names_media(answer["input_id"], named) is True
    assert await input_names_media(answer["input_id"], other) is False
    assert await input_names_media(str(uuid.uuid4()), named) is False


async def test_an_input_whose_write_is_held_past_its_claim_s_horizon_is_written_logged_and_fails_at_the_placement(
    world: SessionWorld,
    media_store: InboundMediaMetaStore,
    blobs: _Blobs,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = await world.opened()
    media_id = await _upload(media_store, blobs)
    write = input_seam._write_input

    async def held_past_the_horizon(*args: Any, **kwargs: Any) -> Any:
        await media_store.make_due(media_id, now=time.time())
        await media_reaper.reap_expired_media_once()
        assert await media_store.get(media_id) is None
        return await write(*args, **kwargs)

    monkeypatch.setattr(input_seam, "_write_input", held_past_the_horizon)
    with caplog.at_level(logging.WARNING, logger=media_claims.__name__):
        answer = await _sent(session_id, media_id)
    assert f"the input {answer['input_id']} is written naming media {media_id}" in caplog.text
    assert await media_store.get(media_id) is None

    await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "input")
    assert world.kind.inputs == []
    (error,) = await world.events_named(session_id, "error")
    assert error.data["code"] == "turn_failed"
