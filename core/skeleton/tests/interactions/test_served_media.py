"""The one reader of stored media by id across the inbound and outbound stores, and its facet door."""

from __future__ import annotations

import base64
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    MediaKind,
    MediaNotFoundError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    StoredMedia,
)

from tai42_skeleton.app import instance
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.conversations.media_meta import (
    CONVERSION_MEDIA_KIND,
    ConversionOutcome,
    InboundMediaMetaStore,
    OutcomeWrite,
)
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.interactions import media_claims, served_media
from tai42_skeleton.interactions.media import store_data_image
from tai42_skeleton.interactions.media_claims import claim_media, settle_media_claim
from tai42_skeleton.interactions.served_media import held_media_ids, load_own_pending_upload, load_served_media
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.interactions.store import InteractionStore

from .._deployment_settings import set_public_base_url
from .._fakes.memory_storage import InMemoryBytesStorage
from ..conversations.conftest import media_meta_on_fakeredis

_PNG = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 24
_DATA_PNG = f"data:image/png;base64,{base64.b64encode(_PNG).decode()}"
_NOT_FOUND = "stored media not found"


@pytest.fixture
def outbound(monkeypatch: pytest.MonkeyPatch, fake_redis, fake_client_ctx):
    # The outbound Redis store, configured; no conversations store, so no inbound record exists.
    monkeypatch.delenv("CONVERSATIONS_REDIS_URL", raising=False)
    set_public_base_url(monkeypatch, "https://cb.example")
    settings = InteractionsSettings()
    monkeypatch.setattr(served_media, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(served_media, "interactions_settings", lambda: settings)
    monkeypatch.setattr(served_media, "interactions_store_configured", lambda: True)
    return SimpleNamespace(store=InteractionStore(settings.key_prefix), redis=fake_redis, monkeypatch=monkeypatch)


@pytest.fixture
async def inbound(outbound):
    # The inbound blob store too: a ``fakeredis[lua]`` metadata store and a blob provider logging its reads.
    monkeypatch = outbound.monkeypatch
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    async with media_meta_on_fakeredis(monkeypatch):
        provider = InMemoryBytesStorage()
        monkeypatch.setattr(instance.app._storage_registry, "_provider", provider)
        yield SimpleNamespace(
            provider=provider,
            store=InboundMediaMetaStore(ConversationsSettings()),
            outbound=outbound,
            monkeypatch=monkeypatch,
        )


async def _seed_inbound(inbound, media_id: str, *, blob: bytes = _PNG, pending: bool = False, kind=MediaKind.IMAGE):
    await inbound.store.put(
        media_id,
        mime="image/png",
        size=len(blob),
        sha256="abc",
        filename="pic.png",
        kind=kind,
        storage_path=f"inbound-media/{media_id}",
        pending=pending,
        owner_channel_id="web",
        owner_participant_identity="alice",
        bound_record_id=None if pending else "msg-1",
        expiry_at=time.time() + 1000,
    )
    inbound.provider.items[f"inbound-media/{media_id}"] = blob


async def test_an_outbound_hit_is_its_mime_and_bytes(outbound):
    media_id = await store_data_image(outbound.store, outbound.redis, _DATA_PNG, ttl_seconds=120)
    record = await load_served_media(media_id, max_bytes=None)
    assert (record.mime, record.data, record.kind, record.filename) == ("image/png", _PNG, MediaKind.IMAGE, None)
    assert 0 < record.expires_in <= 120


async def test_a_bound_inbound_hit_is_its_mime_bytes_kind_and_filename(inbound):
    media_id = "i" * 43
    await _seed_inbound(inbound, media_id, kind=MediaKind.DOCUMENT)
    record = await load_served_media(media_id, max_bytes=None)
    assert (record.mime, record.data, record.kind, record.filename) == (
        "image/png",
        _PNG,
        MediaKind.DOCUMENT,
        "pic.png",
    )
    assert 0 < record.expires_in <= 1000


async def test_a_malformed_id_is_not_found(inbound):
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media("too-short", max_bytes=None)
    assert str(caught.value) == _NOT_FOUND
    assert inbound.provider.calls == []


async def test_an_unknown_id_is_not_found(inbound):
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media("u" * 43, max_bytes=None)
    assert str(caught.value) == _NOT_FOUND


async def test_a_pending_inbound_item_is_not_found_and_its_bytes_are_never_loaded(inbound):
    media_id = "p" * 43
    await _seed_inbound(inbound, media_id, pending=True)
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media(media_id, max_bytes=None)
    assert str(caught.value) == _NOT_FOUND
    assert inbound.provider.calls == []


@pytest.fixture
async def own_upload(inbound):
    media_id = "o" * 43
    await inbound.store.put(
        media_id,
        mime="image/png",
        size=len(_PNG),
        sha256="abc",
        filename="pic.png",
        kind=MediaKind.IMAGE,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + 1000,
        owner_principal="alice",
    )
    inbound.provider.items[f"inbound-media/{media_id}"] = _PNG
    return media_id


async def test_a_principals_own_pending_upload_is_read_for_its_bind_and_stays_pending(inbound, own_upload):
    record = await load_own_pending_upload(own_upload, principal="alice")
    assert record is not None
    assert (record.mime, record.data) == ("image/png", _PNG)
    with pytest.raises(MediaNotFoundError):
        await load_served_media(own_upload, max_bytes=None)


async def test_a_conversions_result_is_served_once_its_file_owns_it_and_not_before(inbound, own_upload):
    inbound.monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    file_id = "f" * 43
    await _seed_inbound(inbound, file_id)
    await claim_media(own_upload, kind=CONVERSION_MEDIA_KIND, record_id=file_id, principal="alice")

    with pytest.raises(MediaNotFoundError):
        await load_served_media(own_upload, max_bytes=None)
    assert inbound.provider.calls == []

    outcome = ConversionOutcome(tool="reader", at=datetime(2026, 5, 1, tzinfo=UTC), media_id=own_upload)
    written = await inbound.store.write_outcome(file_id, to_format="image/png", outcome=outcome)
    assert written is OutcomeWrite.WRITTEN
    await settle_media_claim(own_upload, kind=CONVERSION_MEDIA_KIND, record_id=file_id)

    result = await inbound.store.get(own_upload)
    assert (result.pending, result.bound_record_kind, result.bound_record_id) == (False, CONVERSION_MEDIA_KIND, file_id)
    assert (await load_served_media(own_upload, max_bytes=None)).data == _PNG


@pytest.mark.parametrize("case", ["another principal", "no principal", "expired", "bound", "unknown", "no store"])
async def test_a_media_that_is_not_the_principals_pending_upload_is_not_read(inbound, own_upload, case):
    media_id, principal = own_upload, "alice"
    if case == "another principal":
        principal = "bob"
    elif case == "no principal":
        principal = None
    elif case == "expired":
        await inbound.store.make_due(own_upload, now=time.time() - 1)
    elif case == "bound":
        media_id = "b" * 43
        await _seed_inbound(inbound, media_id)
    elif case == "unknown":
        media_id = "u" * 43
    else:
        inbound.monkeypatch.setattr(served_media, "get_conversations_manager", lambda: SimpleNamespace(durable=False))
    assert await load_own_pending_upload(media_id, principal=principal) is None
    assert inbound.provider.calls == []


async def test_a_pending_upload_whose_blob_is_absent_is_not_found(inbound, own_upload):
    inbound.provider.items.clear()
    with pytest.raises(MediaNotFoundError):
        await load_own_pending_upload(own_upload, principal="alice")


async def test_an_inbound_record_whose_blob_is_absent_is_not_found(inbound):
    media_id = "b" * 43
    await _seed_inbound(inbound, media_id)
    inbound.provider.items.clear()
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media(media_id, max_bytes=None)
    assert str(caught.value) == _NOT_FOUND


async def test_no_media_store_configured_is_not_found(outbound):
    outbound.monkeypatch.setattr(served_media, "interactions_store_configured", lambda: False)
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media("n" * 43, max_bytes=None)
    assert str(caught.value) == _NOT_FOUND


async def test_an_inbound_record_with_no_blob_provider_is_unavailable(inbound):
    media_id = "v" * 43
    await _seed_inbound(inbound, media_id)
    inbound.monkeypatch.setattr(instance.app._storage_registry, "_provider", None)
    with pytest.raises(MediaStoreUnavailableError) as caught:
        await load_served_media(media_id, max_bytes=None)
    assert str(caught.value) == "media store unavailable"


async def test_the_not_found_text_never_names_the_id(inbound):
    media_id = "s" * 43
    await _seed_inbound(inbound, media_id, pending=True)
    with pytest.raises(MediaNotFoundError) as caught:
        await load_served_media(media_id, max_bytes=None)
    assert media_id not in str(caught.value)


async def test_the_too_large_text_never_names_the_id(inbound):
    media_id = "t" * 43
    await _seed_inbound(inbound, media_id)
    with pytest.raises(MediaTooLargeError) as caught:
        await load_served_media(media_id, max_bytes=len(_PNG) - 1)
    assert media_id not in str(caught.value)


async def test_an_inbound_item_over_max_bytes_is_refused_from_its_record_alone(inbound):
    media_id = "l" * 43
    await _seed_inbound(inbound, media_id)
    with pytest.raises(MediaTooLargeError) as caught:
        await load_served_media(media_id, max_bytes=len(_PNG) - 1)
    assert str(caught.value) == f"stored media is {len(_PNG)} bytes, over the {len(_PNG) - 1}-byte limit"
    assert inbound.provider.calls == []


async def test_an_outbound_item_over_max_bytes_is_refused(outbound):
    media_id = await store_data_image(outbound.store, outbound.redis, _DATA_PNG, ttl_seconds=120)
    with pytest.raises(MediaTooLargeError) as caught:
        await load_served_media(media_id, max_bytes=len(_PNG) - 1)
    assert str(caught.value) == f"stored media is {len(_PNG)} bytes, over the {len(_PNG) - 1}-byte limit"


async def test_an_item_of_exactly_max_bytes_is_read(inbound):
    media_id = "e" * 43
    await _seed_inbound(inbound, media_id)
    assert (await load_served_media(media_id, max_bytes=len(_PNG))).data == _PNG
    outbound_id = await store_data_image(inbound.outbound.store, inbound.outbound.redis, _DATA_PNG, ttl_seconds=60)
    assert (await load_served_media(outbound_id, max_bytes=len(_PNG))).data == _PNG


async def test_no_bound_never_refuses_on_size(inbound):
    media_id = "z" * 43
    big = _PNG + b"\x00" * 100_000
    await _seed_inbound(inbound, media_id, blob=big)
    assert (await load_served_media(media_id, max_bytes=None)).data == big


async def test_the_bound_app_reads_a_stored_picture_through_its_media_facet(outbound, process_app_bound):
    media_id = await store_data_image(outbound.store, outbound.redis, _DATA_PNG, ttl_seconds=60)
    stored = await tai42_app.media.read_media(media_id, max_bytes=1_000)
    assert stored == StoredMedia(mime="image/png", data=_PNG)
    with pytest.raises(MediaTooLargeError):
        await tai42_app.media.read_media(media_id, max_bytes=1)
    with pytest.raises(MediaNotFoundError):
        await tai42_app.media.read_media("q" * 43, max_bytes=1_000)


async def test_the_held_ids_are_those_either_store_holds_a_pending_inbound_item_not_among_them(inbound):
    bound, pending = "h" * 43, "g" * 43
    await _seed_inbound(inbound, bound)
    await _seed_inbound(inbound, pending, pending=True)
    outbound_id = await store_data_image(inbound.outbound.store, inbound.outbound.redis, _DATA_PNG, ttl_seconds=60)

    held = await held_media_ids({bound, pending, outbound_id, "u" * 43, "too-short"})

    assert held == {bound, outbound_id}
    assert inbound.provider.calls == []


async def test_no_media_store_configured_holds_no_id(outbound):
    outbound.monkeypatch.setattr(served_media, "interactions_store_configured", lambda: False)
    assert await held_media_ids({"n" * 43}) == frozenset()


async def test_no_ids_read_no_store(monkeypatch):
    def unreachable(*args, **kwargs):
        raise AssertionError("no store is read for no ids")

    monkeypatch.setattr(served_media, "get_conversations_manager", unreachable)
    monkeypatch.setattr(served_media, "interactions_store_configured", unreachable)
    assert await held_media_ids(set()) == frozenset()
