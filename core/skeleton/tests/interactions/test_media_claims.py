"""The media claim rule over the REAL metadata store scripts (``fakeredis[lua]``), with a neutral claiming kind.

A write claims the caller's pending upload before its record's write, settles once its record is written and drops its
claim where the write fails; the ingest settles a written record's claim where it first meets the media (a read, a
claim, a bind, a held check, a step's admission, the reaper) by asking the claiming kind's reader. A media a start
program or a binding's injection adds is admitted only where the platform holds it, and claimed by nothing.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Iterator

import pytest
from fakeredis import aioredis
from tai42_contract.app import tai42_app
from tai42_contract.interactions import MediaKind, MediaNotFoundError, MediaOrigin, StoredMedia

from tai42_skeleton.app import instance
from tai42_skeleton.conversations import media_meta as media_meta_module
from tai42_skeleton.conversations import media_reaper
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore, MediaClaim
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.interactions import media_claims, media_ingest
from tai42_skeleton.interactions.held_media import admit_added_media, refuse_added_pending_media
from tai42_skeleton.interactions.media_claims import (
    ClaimingKind,
    MediaClaimed,
    claim_media,
    drop_media_claim,
    keep_named_media,
    let_go_owned_media,
    register_claiming_kind,
    release_owned_media,
    settle_media_claim,
)
from tai42_skeleton.interactions.served_media import held_media_ids
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.settings.media_ingest import media_retention_settings

from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.template_holders import fresh_referees
from ..conversations.conftest import media_meta_on_fakeredis

pytestmark = pytest.mark.usefixtures("process_app_bound")

_TEXT = b"plain notes"
_NOTE = "note"
_TTL = 600


class _Notes:
    """A neutral claiming record kind: the notes written, each naming its media."""

    def __init__(self) -> None:
        self.written: dict[str, set[str]] = {}
        self.asked: list[tuple[str, str]] = []

    async def names_media(self, record_id: str, media_id: str) -> bool:
        self.asked.append((record_id, media_id))
        return media_id in self.written.get(record_id, set())


class _Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("MEDIA_INGEST_PENDING_TTL_SECONDS", str(_TTL))
    media_retention_settings.cache_clear()
    yield
    media_retention_settings.cache_clear()


@pytest.fixture(autouse=True)
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    async with media_meta_on_fakeredis(monkeypatch) as r:
        yield r


@pytest.fixture
def store(client: aioredis.FakeRedis) -> InboundMediaMetaStore:
    return InboundMediaMetaStore(ConversationsSettings())


@pytest.fixture(autouse=True)
def _referees(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_referees(monkeypatch)


@pytest.fixture(autouse=True)
def storage(monkeypatch: pytest.MonkeyPatch) -> InMemoryBytesStorage:
    provider = InMemoryBytesStorage()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    return provider


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> _Notes:
    kind = _Notes()
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_claiming_kind(ClaimingKind(name=_NOTE, names_media=kind.names_media, retention_seconds=None))
    return kind


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    now = _Clock()
    monkeypatch.setattr(time, "time", now)
    return now


async def _upload(principal: str = "alice") -> str:
    async def source() -> AsyncIterator[bytes]:
        yield _TEXT

    ingested = await media_ingest.ingest_principal_media(
        source=source(), declared_mime="text/plain", filename="notes.txt", declared_size=len(_TEXT), principal=principal
    )
    return ingested.media_id


async def _claim(media_id: str, record_id: str, principal: str = "alice") -> MediaClaimed:
    return await claim_media(media_id, kind=_NOTE, record_id=record_id, principal=principal)


async def _written(notes: _Notes, record_id: str, media_id: str) -> None:
    """The note's claim, then its record written; its settle never runs."""
    assert await _claim(media_id, record_id) is MediaClaimed.MADE
    notes.written[record_id] = {media_id}


async def _owner(store: InboundMediaMetaStore, media_id: str) -> tuple[bool, str | None, str | None]:
    meta = await store.get(media_id)
    assert meta is not None
    return meta.pending, meta.bound_record_kind, meta.bound_record_id


async def _past_horizon(store: InboundMediaMetaStore, media_id: str) -> None:
    await store.make_due(media_id, now=time.time() - 1)


async def _reap(clock: _Clock, at: float) -> int:
    clock.now = at
    return await media_reaper._reap_due_media()


# -- the claim, the settle and the drop ------------------------------------------------------------


async def test_a_claim_moves_the_upload_s_horizon_and_a_second_claim_of_the_record_adds_none(store, notes, clock):
    media_id = await _upload()
    clock.now += 100
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    assert await store.score(media_id) == clock.now + _TTL
    clock.now += 50
    assert await _claim(media_id, "n-1") is MediaClaimed.STANDING
    meta = await store.get(media_id)
    assert meta is not None
    assert meta.claims == (MediaClaim(kind=_NOTE, record_id="n-1"),)
    assert await store.score(media_id) == clock.now - 50 + _TTL


@pytest.mark.parametrize("case", ["unknown", "expired", "another principal's"])
async def test_an_id_no_claim_takes_is_refused_with_the_write(store, notes, case):
    media_id = "u" * 43 if case == "unknown" else await _upload("bob" if case == "another principal's" else "alice")
    if case == "expired":
        await _past_horizon(store, media_id)
    with pytest.raises(BadRequestError) as refused:
        await _claim(media_id, "n-1")
    assert str(refused.value) == f"media {media_id} is unknown, expired or not yours"


async def test_the_first_settle_owns_the_media_and_a_later_one_holds_its_id(store, notes):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    assert await _claim(media_id, "n-2") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-2")
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert await _owner(store, media_id) == (False, _NOTE, "n-2")
    assert await store.score(media_id) is None
    meta = await store.get(media_id)
    assert meta is not None
    assert meta.claims == ()


async def test_a_media_a_record_owns_is_held_by_its_id_by_any_writer(store, notes):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert await _claim(media_id, "n-2", principal="bob") is MediaClaimed.HELD
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")


async def test_a_dropped_claim_leaves_the_upload_pending_to_its_horizon_for_the_next_write(store, notes):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    horizon = await store.score(media_id)
    await drop_media_claim(media_id, kind=_NOTE, record_id="n-1")
    meta = await store.get(media_id)
    assert meta is not None
    assert (meta.pending, meta.claims) == (True, ())
    assert await store.score(media_id) == horizon
    assert await _claim(media_id, "n-2") is MediaClaimed.MADE


async def test_a_settle_finding_its_media_removed_is_logged_with_the_record_and_the_id(store, notes, caplog):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await store.delete(media_id)
    with caplog.at_level(logging.WARNING, logger=media_claims.__name__):
        await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert f"the {_NOTE} n-1 is written naming media {media_id}" in caplog.text
    assert await store.get(media_id) is None


async def test_a_record_s_release_makes_the_media_it_owns_due_for_the_reaper(store, notes, clock):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    await release_owned_media(media_id, kind=_NOTE, record_id="n-2")
    await release_owned_media(media_id, kind="other", record_id="n-1")
    assert await store.score(media_id) is None
    await release_owned_media(media_id, kind=_NOTE, record_id="n-1")
    assert await store.score(media_id) == clock.now


@pytest.mark.parametrize("principal", ["alice", "bob"])
async def test_a_record_named_again_is_refused_the_media_its_namesake_released(store, notes, clock, principal):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    await release_owned_media(media_id, kind=_NOTE, record_id="n-1")
    for record_id in ("n-1", "n-2"):
        with pytest.raises(BadRequestError, match=rf"^media {media_id} is unknown, expired or not yours$"):
            await _claim(media_id, record_id, principal=principal)
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")
    assert await store.score(media_id) == clock.now


@pytest.mark.parametrize("principal", ["alice", "bob"])
async def test_a_step_is_refused_the_media_its_record_released(store, notes, principal):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    await release_owned_media(media_id, kind=_NOTE, record_id="n-1")
    with pytest.raises(BadRequestError, match=rf"^media {media_id} is unknown, expired or not yours$"):
        await admit_added_media(media_id, principal=principal)


# -- a written record's claim settled where the ingest first meets the media ------------------------


async def _read_media(media_id: str) -> StoredMedia:
    return await tai42_app.media.read_media(media_id, max_bytes=1_000)


async def _served(media_id: str) -> bytes:
    from tai42_skeleton.routers import interactions as router

    from ..routers.interactions._harness import make_request

    response = await router.media(make_request("GET", path_params={"media_id": media_id}))
    assert response.status_code == 200
    return bytes(response.body)


@pytest.mark.parametrize("past", [False, True], ids=["before its horizon", "past its horizon"])
@pytest.mark.parametrize(
    "meeting",
    [
        "read_media",
        "the served route",
        "a second write's claim",
        "bind_media",
        "the catch-up's held check",
        "a step's admission",
        "a step's line",
    ],
)
async def test_a_written_unsettled_claim_is_settled_where_the_ingest_first_meets_the_media(store, notes, meeting, past):
    media_id = await _upload()
    await _written(notes, "n-1", media_id)
    if past:
        await _past_horizon(store, media_id)

    if meeting == "read_media":
        assert (await _read_media(media_id)).data == _TEXT
    elif meeting == "the served route":
        assert await _served(media_id) == _TEXT
    elif meeting == "a second write's claim":
        assert await _claim(media_id, "n-2") is MediaClaimed.HELD
    elif meeting == "the catch-up's held check":
        assert await held_media_ids({media_id}) == {media_id}
    elif meeting == "a step's admission":
        await admit_added_media(media_id, principal="bob")
    elif meeting == "a step's line":
        await refuse_added_pending_media(media_id, principal="alice")
    else:
        held = await media_ingest.bind_media(
            media_id, origin=MediaOrigin(channel_id="web", participant_identity="v-1", message_id="m-1")
        )
        assert (held.media_id, held.pending) == (media_id, False)

    assert await _owner(store, media_id) == (False, _NOTE, "n-1")
    assert (await _read_media(media_id)).data == _TEXT


async def test_a_claim_whose_record_is_not_yet_written_is_still_refused_as_pending(store, notes):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    with pytest.raises(MediaNotFoundError):
        await _read_media(media_id)
    with pytest.raises(BadRequestError):
        await _claim(media_id, "n-2", principal="bob")
    assert await _owner(store, media_id) == (True, None, None)
    assert notes.asked == [("n-1", media_id), ("n-1", media_id)]


async def test_a_claim_of_a_kind_no_reader_is_registered_for_raises_where_it_is_met(store, notes, monkeypatch):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    monkeypatch.setattr(media_claims, "_KINDS", {})
    with pytest.raises(LookupError, match="no reader is registered"):
        await _read_media(media_id)


# -- a media a start program or a binding's injection adds -------------------------------------------

_PENDING_ADDED = (
    "is a pending upload no record holds: a start program and a state binding add only a media a record holds "
    "or an image an ask or a notification stored"
)


async def _unchanged_pending(store: InboundMediaMetaStore, media_id: str, horizon: float | None) -> None:
    meta = await store.get(media_id)
    assert meta is not None
    assert (meta.pending, meta.claims) == (True, ())
    assert await store.score(media_id) == horizon


@pytest.mark.parametrize("admission", [admit_added_media, refuse_added_pending_media], ids=["attachment", "line"])
async def test_the_principal_s_own_pending_upload_a_step_adds_is_refused_unclaimed_its_horizon_unmoved(
    store, notes, clock, admission
):
    media_id = await _upload()
    horizon = await store.score(media_id)
    clock.now += 100
    with pytest.raises(BadRequestError) as refused:
        await admission(media_id, principal="alice")
    assert str(refused.value) == f"media {media_id} {_PENDING_ADDED}"
    await _unchanged_pending(store, media_id, horizon)
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")


@pytest.mark.parametrize("admission", [admit_added_media, refuse_added_pending_media], ids=["attachment", "line"])
@pytest.mark.parametrize("case", ["another principal's", "expired"])
async def test_another_s_or_an_expired_pending_upload_a_step_adds_is_refused_as_any_write_refuses_it(
    store, notes, case, admission
):
    media_id = await _upload("bob" if case == "another principal's" else "alice")
    if case == "expired":
        await _past_horizon(store, media_id)
    horizon = await store.score(media_id)
    with pytest.raises(BadRequestError) as refused:
        await admission(media_id, principal="alice")
    assert str(refused.value) == f"media {media_id} is unknown, expired or not yours"
    await _unchanged_pending(store, media_id, horizon)


async def test_an_unknown_id_a_step_adds_is_refused_as_an_attachment_and_left_to_its_reader_in_a_line(store, notes):
    media_id = "u" * 43
    with pytest.raises(BadRequestError) as refused:
        await admit_added_media(media_id, principal="alice")
    assert str(refused.value) == f"media {media_id} is unknown, expired or not yours"
    await refuse_added_pending_media(media_id, principal="alice")


async def test_a_media_a_record_holds_is_admitted_to_any_step_past_the_pending_life_and_stays_that_record_s(
    store, notes, clock
):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    clock.now += _TTL * 3
    assert await admit_added_media(media_id, principal="bob") is MediaKind.DOCUMENT
    await refuse_added_pending_media(media_id, principal="bob")
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")
    assert await store.score(media_id) is None


# -- the catch-up's held check ---------------------------------------------------------------------


async def test_the_held_check_leaves_out_a_pending_upload_no_written_record_claims(store, notes):
    unclaimed, claimed = await _upload(), await _upload()
    assert await _claim(claimed, "n-1") is MediaClaimed.MADE
    assert await held_media_ids({unclaimed, claimed}) == frozenset()
    assert await _owner(store, claimed) == (True, None, None)


# -- the reaper ---------------------------------------------------------------------------------


async def test_the_reaper_removes_a_claimed_upload_whose_write_never_ran(store, notes, storage, clock):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    assert await _reap(clock, at=time.time() + _TTL + 1) == 1
    assert await store.get(media_id) is None
    assert storage.items == {}


async def test_the_reaper_settles_a_written_unsettled_claim_and_keeps_the_media(store, notes, storage, clock):
    media_id = await _upload()
    await _written(notes, "n-1", media_id)
    assert await _reap(clock, at=time.time() + _TTL + 1) == 0
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")
    assert await store.score(media_id) is None
    assert list(storage.items) == [f"inbound-media/{media_id}"]


async def test_a_claim_made_late_in_the_upload_s_life_moves_its_horizon_past_the_upload_s_own(
    store, notes, storage, monkeypatch, clock
):
    media_id = await _upload()
    upload_horizon = await store.score(media_id)
    assert upload_horizon is not None
    clock.now = upload_horizon - 1
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    assert await _reap(clock, at=upload_horizon + 1) == 0
    notes.written["n-1"] = {media_id}
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert await _owner(store, media_id) == (False, _NOTE, "n-1")


async def test_a_media_claimed_again_between_the_reaper_s_read_and_its_removal_is_kept(
    store, notes, storage, monkeypatch, clock
):
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    due = time.time() + _TTL + 1
    names_media = notes.names_media

    async def claimed_again_while_asked(record_id: str, asked_media_id: str) -> bool:
        if not notes.asked:
            await names_media(record_id, asked_media_id)
            clock.now = due - 1
            assert await _claim(asked_media_id, "n-2") is MediaClaimed.MADE
            clock.now = due
            return False
        return await names_media(record_id, asked_media_id)

    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_claiming_kind(ClaimingKind(name=_NOTE, names_media=claimed_again_while_asked, retention_seconds=None))
    assert await _reap(clock, at=due) == 0
    meta = await store.get(media_id)
    assert meta is not None
    assert meta.claims == (MediaClaim(kind=_NOTE, record_id="n-1"), MediaClaim(kind=_NOTE, record_id="n-2"))
    assert list(storage.items) == [f"inbound-media/{media_id}"]


async def test_a_kind_with_a_retention_gives_its_settled_media_that_horizon(store, monkeypatch, clock):
    notes = _Notes()
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_claiming_kind(ClaimingKind(name=_NOTE, names_media=notes.names_media, retention_seconds=90))
    media_id = await _upload()
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert await store.score(media_id) == clock.now + 90


# -- a media its record's write lets go --------------------------------------------------------------


async def _owned_by_a_note(notes: _Notes) -> str:
    media_id = await _upload()
    await _written(notes, "n-1", media_id)
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    notes.asked.clear()
    return media_id


async def test_a_media_let_go_whose_release_never_ran_is_removed_once_its_mark_is_due(store, notes, storage, clock):
    media_id = await _owned_by_a_note(notes)
    await let_go_owned_media(media_id, kind=_NOTE, record_id="n-1")
    notes.written.clear()

    assert await _reap(clock, at=clock.now + _TTL - 1) == 0
    assert await _reap(clock, at=clock.now + 2) == 1

    assert notes.asked == [("n-1", media_id)]
    assert await store.get(media_id) is None
    assert storage.items == {}


async def test_a_media_let_go_and_released_is_removed_at_the_next_pass(store, notes, storage, clock):
    media_id = await _owned_by_a_note(notes)
    await let_go_owned_media(media_id, kind=_NOTE, record_id="n-1")
    notes.written.clear()
    await release_owned_media(media_id, kind=_NOTE, record_id="n-1")
    assert await _reap(clock, at=clock.now) == 1
    assert storage.items == {}


@pytest.mark.parametrize("by", ["the failed write", "the reaper"])
async def test_a_media_let_go_that_its_record_still_names_goes_back_to_its_record_s_life(
    store, notes, storage, clock, by
):
    media_id = await _owned_by_a_note(notes)
    await let_go_owned_media(media_id, kind=_NOTE, record_id="n-1")
    if by == "the failed write":
        await keep_named_media(media_id)
    else:
        assert await _reap(clock, at=clock.now + _TTL + 1) == 0
    assert await store.score(media_id) is None
    meta = await store.get(media_id)
    assert meta is not None
    assert meta.let_go is False
    assert await _claim(media_id, "n-2", principal="bob") is MediaClaimed.HELD
    assert await _reap(clock, at=clock.now + _TTL * 3) == 0
    assert list(storage.items) == [f"inbound-media/{media_id}"]


async def test_only_the_record_that_owns_a_media_lets_it_go(store, notes):
    media_id = await _owned_by_a_note(notes)
    await let_go_owned_media(media_id, kind=_NOTE, record_id="n-2")
    pending = await _upload()
    horizon = await store.score(pending)
    await let_go_owned_media(pending, kind=_NOTE, record_id="n-1")
    assert (await store.score(media_id), await store.score(pending)) == (None, horizon)


async def test_a_mark_made_while_the_record_is_asked_stands(store, notes, storage, monkeypatch, clock):
    media_id = await _owned_by_a_note(notes)
    await let_go_owned_media(media_id, kind=_NOTE, record_id="n-1")

    async def marked_again_while_asked(record_id: str, asked_media_id: str) -> bool:
        await let_go_owned_media(asked_media_id, kind=_NOTE, record_id=record_id)
        return True

    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_claiming_kind(ClaimingKind(name=_NOTE, names_media=marked_again_while_asked, retention_seconds=None))
    due = clock.now + _TTL + 1
    assert await _reap(clock, at=due) == 0
    meta = await store.get(media_id)
    assert meta is not None
    assert (meta.let_go, await store.score(media_id)) == (True, due + _TTL)


# -- the settle's cost on the success path -----------------------------------------------------------


async def test_the_claim_and_the_settle_of_a_fresh_upload_are_one_script_each_and_ask_no_reader(
    store, notes, monkeypatch
):
    media_id = await _upload()
    scripts: list[str] = []
    run = media_meta_module.eval_script

    async def counted(r, script, *args):
        scripts.append(script.split("-- conversations:media-meta:", 1)[1].split("\n", 1)[0])
        return await run(r, script, *args)

    monkeypatch.setattr(media_meta_module, "eval_script", counted)
    assert await _claim(media_id, "n-1") is MediaClaimed.MADE
    await settle_media_claim(media_id, kind=_NOTE, record_id="n-1")
    assert scripts == ["claim", "settle"]
    assert notes.asked == []
