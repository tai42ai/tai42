"""The media an operator's send names: a pending upload of the operator's becomes the sent record's before the channel
is handed it, an id no write may take refuses the send, and a file the claim rule does not govern is sent as it is."""

from __future__ import annotations

import base64
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.channels import ReplyOption
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind, MediaNotFoundError

from tai42_skeleton.app import instance
from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.media_meta import InboundMediaMeta, InboundMediaMetaStore
from tai42_skeleton.conversations.record_write import RecordWriteMixin
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.interactions import media_claims, served_media
from tai42_skeleton.interactions.media import store_data_image
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.settings.media_ingest import media_ingest_settings

from .._deployment_settings import set_public_base_url
from .._interactions_store import configure_interactions_store
from .conftest import (
    FakeChannel,
    FakeManager,
    _all_record_ids,
    _channel_route,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    echo,
    media_meta_on_fakeredis,
)

_BASE = "https://box.example/tai"
_PICTURE = bytes.fromhex("89504e470d0a1a0a") + b"\x00" * 24
_ADDRESS = "+15550002222"


def _media_id(letter: str) -> str:
    return letter * 43


def _image(url: str) -> MediaItem:
    return MediaItem(kind=MediaKind.IMAGE, url=url)


def _served(media_id: str) -> MediaItem:
    return _image(f"{MEDIA_ROUTE_PREFIX}{media_id}")


class _Blobs:
    """The blob store: every path holds the one picture."""

    async def load_bytes(self, path: str) -> bytes:
        return _PICTURE


class _FetchingChannel(FakeChannel):
    """A channel that fetches each served file of a message by its url as it sends it."""

    supports_media_notifications = True
    supports_interactive_notifications = True

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[bytes | None] = []

    async def notify(self, notification):
        items = [*(notification.media or []), *([notification.header] if notification.header else [])]
        for item in items:
            _, served, media_id = item.url.rpartition(MEDIA_ROUTE_PREFIX)
            if not served:
                continue
            try:
                self.fetched.append((await load_served_media(media_id, max_bytes=None)).data)
            except MediaNotFoundError:
                self.fetched.append(None)
        return await super().notify(notification)


@dataclass
class _Line:
    """The line's route served by its manager, and the channel its messages go out on."""

    manager: FakeManager
    channel: _FetchingChannel

    async def upload(self, media_id: str, principal: str = "op-1", *, pending_for: float = 600) -> None:
        await self.manager.media_meta.put(
            media_id,
            mime="image/png",
            size=len(_PICTURE),
            sha256="abc",
            filename="pic.png",
            kind=MediaKind.IMAGE,
            storage_path=f"inbound-media/{media_id}",
            pending=True,
            owner_channel_id="",
            owner_participant_identity="",
            bound_record_id=None,
            expiry_at=time.time() + pending_for,
            owner_principal=principal,
        )

    async def meta(self, media_id: str) -> InboundMediaMeta:
        meta = await self.manager.media_meta.get(media_id)
        assert meta is not None
        return meta

    async def send(self, **rich: Any) -> str:
        [route] = (await self.manager.list_routes())[0].values()
        message_id = await turn_module.operator_send(
            route=route,
            thread_id=f"bridge:{route.route_name}:{_ADDRESS}",
            client_address=_ADDRESS,
            text="here it is",
            operator_principal="op-1",
            **rich,
        )
        await _settle()
        return message_id


@pytest.fixture
async def line(conversations_env: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Line]:
    set_public_base_url(monkeypatch, _BASE)
    for name in ("tool-line", "line"):
        conversations_env.seed_route(name)
    monkeypatch.setattr(media_claims, "_KINDS", {})
    register_platform_claiming_kinds()
    monkeypatch.setattr(instance.app._storage_registry, "_provider", _Blobs())
    channel = _FetchingChannel()
    manager = FakeManager(_tool_channel_route())
    _wire(monkeypatch, manager, channel)
    for module in (media_claims, served_media):
        monkeypatch.setattr(module, "get_conversations_manager", lambda: manager)
    async with media_meta_on_fakeredis(monkeypatch):
        yield _Line(manager, channel)


async def test_a_fresh_upload_an_operator_sends_is_served_to_the_channel_that_fetches_it(line):
    picture, banner = _media_id("p"), _media_id("b")
    await line.upload(picture)
    await line.upload(banner)

    await line.send(
        media=[_image(f"{_BASE}{MEDIA_ROUTE_PREFIX}{picture}")],
        header=_served(banner),
        options=[ReplyOption(text="Ok")],
    )

    assert line.channel.fetched == [_PICTURE, _PICTURE]


async def test_a_sent_upload_is_the_sent_record_s_and_lives_past_the_pending_horizon(line):
    picture, banner = _media_id("p"), _media_id("b")
    await line.upload(picture)
    await line.upload(banner)

    message_id = await line.send(media=[_served(picture)], header=_served(banner), options=[ReplyOption(text="Ok")])

    pending_ends = time.time() + media_ingest_settings().pending_ttl_seconds
    assert conversations_settings().answer_retention_ttl_seconds > media_ingest_settings().pending_ttl_seconds
    for media_id in (picture, banner):
        meta = await line.meta(media_id)
        assert (meta.pending, meta.bound_record_kind, meta.bound_record_id) == (
            False,
            ROUTE_RECORD_MEDIA_KIND,
            message_id,
        )
        horizon = await line.manager.media_meta.score(media_id)
        assert horizon is not None
        assert horizon > pending_ends


async def test_a_sent_upload_is_in_the_next_turn_s_line(line, monkeypatch):
    seen: list[Any] = []

    def answering(kwargs: dict[str, Any]) -> Any:
        seen.append(kwargs["turn"]["lines"])
        return echo(kwargs)

    _wire_tool(monkeypatch, answering)
    picture = _media_id("p")
    await line.upload(picture)

    await line.send(media=[_served(picture)])
    await turn_module.accept(
        "twilio",
        "+15550001111",
        _ADDRESS,
        _ADDRESS,
        "thanks",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert seen == [[{"role": "assistant", "content": "here it is", "attachments": [picture]}]]


async def test_a_claim_its_settle_missed_is_settled_by_the_channel_s_fetch(line, monkeypatch):
    picture, banner = _media_id("p"), _media_id("b")
    await line.upload(picture)
    await line.upload(banner)
    settle = InboundMediaMetaStore.settle
    missed: list[str] = []

    async def missing_the_first_of_each(self: InboundMediaMetaStore, media_id: str, **claim: Any) -> int:
        if media_id not in missed:
            missed.append(media_id)
            raise ConnectionError("the media store is gone")
        return await settle(self, media_id, **claim)

    monkeypatch.setattr(InboundMediaMetaStore, "settle", missing_the_first_of_each)

    message_id = await line.send(media=[_served(picture)], header=_served(banner), options=[ReplyOption(text="Ok")])

    assert missed == [picture, banner]
    assert line.channel.fetched == [_PICTURE, _PICTURE]
    for media_id in (picture, banner):
        assert (await line.meta(media_id)).bound_record_id == message_id


@pytest.mark.parametrize("named", ["another's", "unknown", "expired"])
@pytest.mark.parametrize("place", ["media", "header"])
async def test_an_id_the_operator_may_not_take_refuses_the_send_with_nothing_written_or_sent(line, named, place):
    mine, refused = _media_id("m"), _media_id("r")
    await line.upload(mine)
    if named == "another's":
        await line.upload(refused, principal="op-2")
    if named == "expired":
        await line.upload(refused, pending_for=-1)
    rich = (
        {"media": [_served(mine), _served(refused)]}
        if place == "media"
        else {"media": [_served(mine)], "header": _served(refused), "options": [ReplyOption(text="Ok")]}
    )

    with pytest.raises(BadRequestError, match=f"^media {refused} is unknown, expired or not yours$"):
        await line.send(**rich)

    assert await _all_record_ids(_store()) == []
    assert line.channel.sends == []
    meta = await line.meta(mine)
    assert (meta.pending, meta.claims, meta.owner_principal) == (True, (), "op-1")


async def test_a_failed_record_write_leaves_the_upload_the_operator_s_own(line, monkeypatch):
    picture = _media_id("p")
    await line.upload(picture)

    async def failing_create(self: object, *args: object, **kwargs: object) -> str:
        raise ConnectionError("the record store is gone")

    with monkeypatch.context() as broken:
        broken.setattr(RecordWriteMixin, "create_record", failing_create)
        with pytest.raises(ConnectionError):
            await line.send(media=[_served(picture)])

    meta = await line.meta(picture)
    assert (meta.pending, meta.claims, meta.owner_principal) == (True, (), "op-1")
    assert line.channel.sends == []
    message_id = await line.send(media=[_served(picture)])
    assert (await line.meta(picture)).bound_record_id == message_id


@pytest.mark.parametrize("target_kind", ["tool", "agent"])
async def test_an_outside_url_is_sent_as_it_is_whatever_the_target(line, target_kind):
    if target_kind == "agent":
        line.manager._routes = {"line": _channel_route()}
    outside = [
        _image("https://cdn.example/p.png"),
        _image(f"https://other.example{MEDIA_ROUTE_PREFIX}{_media_id('o')}"),
    ]

    await line.send(media=outside)

    assert line.channel.sends[0].media == outside


async def test_an_ask_s_stored_image_is_sent_claimed_by_nothing(line, monkeypatch, fake_redis, fake_client_ctx):
    configure_interactions_store(monkeypatch)
    monkeypatch.setattr(served_media, "client_ctx", fake_client_ctx)
    store = InteractionStore(interactions_settings().key_prefix)
    data_url = f"data:image/png;base64,{base64.b64encode(_PICTURE).decode('ascii')}"
    stored = await store_data_image(store, fake_redis, data_url, ttl_seconds=120)
    picture = _media_id("p")
    await line.upload(picture)

    message_id = await line.send(media=[_served(stored), _served(picture)])

    assert line.channel.fetched == [_PICTURE, _PICTURE]
    assert await line.manager.media_meta.get(stored) is None
    assert (await line.meta(picture)).bound_record_id == message_id
