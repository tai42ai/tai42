"""The api door message's media: a served reference of this deployment claimed by the route's record, settled once
it is written and dropped where the write is refused or fails; any other url reaches a tool target as it is and
refuses the write on an agent or a session target."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.media_meta import InboundMediaMeta
from tai42_skeleton.conversations.record_write import RecordWriteMixin
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.interactions import media_claims
from tai42_skeleton.operations.errors import BadRequestError

from .._deployment_settings import set_public_base_url
from .conftest import (
    FakeManager,
    _accepting_callback,
    _all_record_ids,
    _api_route,
    _connected,
    _settle,
    _store,
    _tool_api_route,
    _wire,
    _wire_tool,
    echo,
    media_meta_on_fakeredis,
)
from .fetched_media import stored_ask_image

_BASE = "https://box.example/tai"
_PNG = "data:image/png;base64,iVBORw0KGgo="


def _media_id(letter: str) -> str:
    return letter * 43


def _served(media_id: str) -> MediaItem:
    return MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{media_id}")


def _image(url: str) -> MediaItem:
    return MediaItem(kind=MediaKind.IMAGE, url=url)


@pytest.fixture(autouse=True)
async def _media(conversations_env: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    set_public_base_url(monkeypatch, _BASE)
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    async with media_meta_on_fakeredis(monkeypatch):
        yield


def _wired(monkeypatch: pytest.MonkeyPatch, manager: FakeManager) -> FakeManager:
    _wire(monkeypatch, manager)
    monkeypatch.setattr(media_claims, "get_conversations_manager", lambda: manager)
    return manager


async def _upload(manager: FakeManager, media_id: str, principal: str = "alice") -> None:
    await manager.media_meta.put(
        media_id,
        mime="image/png",
        size=42,
        sha256="abc",
        filename="pic.png",
        kind=MediaKind.IMAGE,
        storage_path=f"inbound-media/{media_id}",
        pending=True,
        owner_channel_id="",
        owner_participant_identity="",
        bound_record_id=None,
        expiry_at=time.time() + 600,
        owner_principal=principal,
    )


async def _meta(manager: FakeManager, media_id: str) -> InboundMediaMeta:
    meta = await manager.media_meta.get(media_id)
    assert meta is not None
    return meta


async def _pending_unclaimed(manager: FakeManager, media_id: str) -> bool:
    meta = await _meta(manager, media_id)
    return meta.pending and meta.claims == () and meta.owner_principal == "alice"


async def _send(attachments: list[MediaItem] | None, route: str = "tool-api", principal: str = "alice") -> str:
    result = await api_door_module.submit_api_message(
        route, "user-7", "see", principal, WAIT_TIMEOUT_S, attachments=attachments, client_connected=_connected
    )
    await _settle()
    return result.message_id


async def test_an_upload_named_by_its_served_reference_is_owned_by_the_message_s_record(monkeypatch):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    a, b = _media_id("a"), _media_id("b")
    await _upload(manager, a)
    await _upload(manager, b)

    message_id = await _send([_served(a), _image(f"{_BASE}{MEDIA_ROUTE_PREFIX}{b}")])

    for media_id in (a, b):
        meta = await _meta(manager, media_id)
        assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (
            False,
            ROUTE_RECORD_MEDIA_KIND,
            message_id,
        )


async def test_an_unknown_id_refuses_the_write_with_no_record_written(monkeypatch):
    _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    unknown = _media_id("u")

    with pytest.raises(BadRequestError, match=f"media {unknown} is unknown, expired or not yours"):
        await _send([_served(unknown)])

    assert await _all_record_ids(_store()) == []


async def test_a_later_id_s_refusal_drops_the_earlier_claim_and_the_corrected_message_takes_both(monkeypatch):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    a, expired, c = _media_id("a"), _media_id("e"), _media_id("c")
    await _upload(manager, a)
    await _upload(manager, c)

    with pytest.raises(BadRequestError, match=f"media {expired} is unknown"):
        await _send([_served(a), _served(expired)])
    assert await _pending_unclaimed(manager, a)
    assert await _all_record_ids(_store()) == []

    message_id = await _send([_served(a), _served(c)])
    for media_id in (a, c):
        assert (await _meta(manager, media_id)).bound_record_id == message_id


async def test_an_ask_s_stored_image_is_accepted_claimed_by_nothing(monkeypatch, fake_redis, fake_client_ctx):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)

    message_id = await _send([_served(stored)])

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.inbound_attachments == [_served(stored)]
    assert await manager.media_meta.get(stored) is None


async def test_another_principal_s_upload_refuses_the_write(monkeypatch):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    theirs = _media_id("t")
    await _upload(manager, theirs, principal="bob")

    with pytest.raises(BadRequestError, match=f"media {theirs} is unknown, expired or not yours"):
        await _send([_served(theirs)])

    assert (await _meta(manager, theirs)).claims == ()


async def test_a_rate_capped_write_drops_its_claims(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "2")
    conversations_settings.cache_clear()
    caps_module._CAPS_CACHE.clear()
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    a = _media_id("a")
    await _upload(manager, a)
    for _ in range(2):
        await _send(None)

    with pytest.raises(caps_module.AddressRateLimitedError):
        await _send([_served(a)])

    assert await _pending_unclaimed(manager, a)


async def test_a_failed_record_create_drops_its_claims(monkeypatch):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    a = _media_id("a")
    await _upload(manager, a)

    async def failing_create(self: object, *args: object, **kwargs: object) -> str:
        raise ConnectionError("the record store is gone")

    monkeypatch.setattr(RecordWriteMixin, "create_record", failing_create)
    with pytest.raises(ConnectionError):
        await _send([_served(a)])

    assert await _pending_unclaimed(manager, a)


async def test_a_media_an_earlier_message_holds_is_carried_by_a_second_staying_the_first_s(monkeypatch):
    manager = _wired(monkeypatch, FakeManager(_tool_api_route()))
    _wire_tool(monkeypatch, echo)
    a = _media_id("a")
    await _upload(manager, a)

    first = await _send([_served(a)])
    second = await _send([_served(a)])

    assert (await _meta(manager, a)).bound_record_id == first
    record = await _store().get_record(second)
    assert record is not None
    assert record.inbound_attachments == [_served(a)]


async def test_another_url_reaches_a_tool_target_s_payload_as_it_is(monkeypatch):
    _wired(monkeypatch, FakeManager(_tool_api_route(start_expr=".")))
    seen: list[Any] = []

    def capture(kwargs: dict) -> str:
        seen.append(kwargs["attachments"])
        return echo(kwargs)

    _wire_tool(monkeypatch, capture)
    others = [
        _image("https://cdn.example/p.png"),
        _image(_PNG),
        _image(f"https://other.example{MEDIA_ROUTE_PREFIX}{_media_id('o')}"),
    ]

    await _send(others)

    assert seen == [[item.model_dump(mode="json") for item in others]]


@pytest.mark.parametrize("target_kind", ["agent", "session"])
@pytest.mark.parametrize(
    "other",
    [
        _image("https://cdn.example/p.png"),
        _image(_PNG),
        MediaItem(kind=MediaKind.LINK, url="https://docs.example/p"),
        _image(f"https://other.example{MEDIA_ROUTE_PREFIX}{_media_id('o')}"),
    ],
)
@pytest.mark.parametrize("initial_mode", ["agent", "manual"])
async def test_another_url_refuses_the_write_on_an_agent_or_a_session_target(
    monkeypatch, target_kind, other, initial_mode
):
    manager = _wired(monkeypatch, FakeManager(_api_route(target_kind=target_kind, initial_mode=initial_mode)))
    a = _media_id("a")
    await _upload(manager, a)

    with pytest.raises(BadRequestError, match=r"^attachment 1 is no media of this platform: ") as refused:
        await _send([_served(a), other], route="chat")

    assert refused.value.extra == {"field": "attachments"}
    assert await _all_record_ids(_store()) == []
    assert await _pending_unclaimed(manager, a)
