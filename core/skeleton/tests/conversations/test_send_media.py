"""The media a send outside a turn's reply names: a notification, an ask, and a channel plugin's own send.

On a route the acting principal's pending upload becomes the send record's before the channel is called, so the channel
that fetches it is served it. A send no record is written for (an address with no route, the in-app feed, the inbox, no
conversations store) names only a media the platform holds. An id refused leaves nothing written and nothing sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.channels import ChannelAddress, ChannelAddressError, ChannelNotification, ReplyOption
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import InteractionResponse, MediaItem
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.channels.notifications_sink import read_notifications
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import sends as sends_module
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.sends import send_recorded
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions import served_media
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import BadRequestError

from .._deployment_settings import set_public_base_url
from .._fakes.caller_identity import caller_identity, executing_as
from .._fakes.principal_rows import principal_rows
from .._interactions_store import await_add_event
from .conftest import LuaEnv, _channel_route, send_records
from .fetched_media import PICTURE, FetchingChannel, Uploads, media_id, served, stored_ask_image, uploads_of

pytestmark = pytest.mark.usefixtures("_acting")

_CHANNEL = "twilio"
_ADDRESS = "+15550002222"
_IDENTITY = "+15550001111"
_ACTING = "alice"


@pytest.fixture
def _acting(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    principal_rows(monkeypatch, {_ACTING: "human"})
    with executing_as(caller_identity("alice-key", owner=_ACTING)):
        yield


@dataclass
class _World:
    channel: FetchingChannel
    uploads: Uploads
    lua: LuaEnv
    redis: Any

    async def routed(self) -> None:
        await self.lua.manager.put_route(_channel_route())

    async def nothing_written(self) -> bool:
        feed = await read_notifications(_ACTING, deployment_wide=True)
        store = InteractionStore(interactions_settings().key_prefix)
        return not (
            await send_records(self.lua) or self.channel.sends or self.channel.delivered or feed
        ) and not await self.redis.xrange(store.events_key)


@pytest.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch, lua_env: LuaEnv, sink_redis: Any, fake_client_ctx: Any, register_channel: Any
) -> AsyncIterator[_World]:
    set_public_base_url(monkeypatch, "https://box.example")
    monkeypatch.setattr(helper_module, "client_ctx", fake_client_ctx)
    for module in (notify_module, served_media):
        monkeypatch.setattr(module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(delivery_module, "_spawn", lambda coro: coro.close())
    channel = register_channel(_CHANNEL, FetchingChannel())
    async with uploads_of(monkeypatch, lua_env.manager) as uploads:
        yield _World(channel, uploads, lua_env, sink_redis)


async def _notify(media: Sequence[MediaItem], header: MediaItem | None = None) -> None:
    rich = {} if header is None else {"header": header, "options": [ReplyOption(text="Ok")]}
    await notify_user(
        ChannelNotification(message="here it is", recipient=_ADDRESS, media=list(media) or None, **rich),
        channel=_CHANNEL,
    )


async def _feed(media: Sequence[MediaItem]) -> None:
    await notify_user(ChannelNotification(message="here it is", media=list(media)))


async def _ask(media: Sequence[MediaItem], channel: str | None = _CHANNEL) -> None:
    async def answer() -> None:
        store = InteractionStore(interactions_settings().key_prefix)
        async with helper_module.client_ctx(RedisClient, interactions_settings().redis) as redis:
            interaction_id, group_id = await await_add_event(redis, store)
            response = InteractionResponse(
                interaction_id=interaction_id, answer="yes", answered_by="alice", answered_at=datetime.now(UTC)
            )
            assert await store.record_answer(redis, response, group_id, reply_ttl=60) is True

    answerer = asyncio.create_task(answer())
    try:
        await ask(
            "proceed?", channel=channel, recipient=None if channel is None else _ADDRESS, timeout=5, media=list(media)
        )
        await answerer
    finally:
        answerer.cancel()


async def _ask_inbox(media: Sequence[MediaItem]) -> None:
    await _ask(media, channel=None)


async def _plugin_send(media: Sequence[MediaItem]) -> None:
    content = AnswerPart(message="here it is", media=list(media))
    channel = sends_module.resolve_channel(_CHANNEL)

    await send_recorded(
        channel=_CHANNEL,
        our_identity=_IDENTITY,
        client_address=_ADDRESS,
        content=content,
        send=lambda: channel.notify(ChannelNotification(message="here it is", recipient=_ADDRESS, media=list(media))),
    )


type _Sending = Callable[[Sequence[MediaItem]], Awaitable[None]]

_CHANNEL_SENDS = [
    pytest.param(_notify, id="a notification"),
    pytest.param(_ask, id="an ask"),
    pytest.param(_plugin_send, id="a channel's own send"),
]


@pytest.mark.parametrize("sending", _CHANNEL_SENDS)
async def test_an_upload_a_send_on_a_route_names_is_the_record_s_and_served_to_the_channel(
    world: _World, sending: _Sending
) -> None:
    await world.routed()
    picture = media_id("p")
    await world.uploads.upload(picture, _ACTING)

    await sending([served(picture)])

    assert world.channel.fetched == [PICTURE]
    [record] = await send_records(world.lua)
    assert await world.uploads.owner(picture) == (False, ROUTE_RECORD_MEDIA_KIND, record.message_id)


async def test_a_notification_s_header_is_taken_as_its_files_are(world: _World) -> None:
    await world.routed()
    picture, banner = media_id("p"), media_id("b")
    await world.uploads.upload(picture, _ACTING)
    await world.uploads.upload(banner, _ACTING)

    await _notify([served(picture)], header=served(banner))

    assert world.channel.fetched == [PICTURE, PICTURE]
    [record] = await send_records(world.lua)
    assert await world.uploads.owner(banner) == (False, ROUTE_RECORD_MEDIA_KIND, record.message_id)


@pytest.mark.parametrize("case", ["another's", "expired", "unknown"])
@pytest.mark.parametrize("sending", _CHANNEL_SENDS)
async def test_an_id_the_send_may_not_take_refuses_it_with_nothing_written_or_sent(
    world: _World, sending: _Sending, case: str
) -> None:
    await world.routed()
    mine, refused = media_id("m"), media_id("r")
    await world.uploads.upload(mine, _ACTING)
    await world.uploads.refused(case, refused, _ACTING)

    with pytest.raises(BadRequestError, match=f"^media {refused} is unknown, expired or not yours$"):
        await sending([served(mine), served(refused)])

    assert await world.nothing_written()
    assert await world.uploads.left_as_uploaded(mine, _ACTING)


@pytest.mark.parametrize("case", ["the principal's own", "another's", "expired", "unknown"])
@pytest.mark.parametrize(
    "sending", [*_CHANNEL_SENDS, pytest.param(_feed, id="the in-app feed"), pytest.param(_ask_inbox, id="the inbox")]
)
async def test_a_send_no_record_is_written_for_refuses_a_media_the_platform_does_not_hold(
    world: _World, sending: _Sending, case: str
) -> None:
    named = media_id("n")
    if case == "the principal's own":
        await world.uploads.upload(named, _ACTING)
    else:
        await world.uploads.refused(case, named, _ACTING)

    with pytest.raises(BadRequestError, match=f"^media {named} is unknown, expired or not yours$"):
        await sending([served(named)])

    assert await world.nothing_written()
    if case == "the principal's own":
        assert await world.uploads.left_as_uploaded(named, _ACTING)


@pytest.mark.parametrize("routed", [True, False], ids=["on a route", "off every route"])
@pytest.mark.parametrize("sending", _CHANNEL_SENDS)
async def test_a_media_a_record_owns_and_an_ask_s_stored_image_go_out_claimed_by_nothing(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    fake_redis: Any,
    fake_client_ctx: Any,
    sending: _Sending,
    routed: bool,
) -> None:
    if routed:
        await world.routed()
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    owned = media_id("o")
    await world.uploads.upload(owned, "somebody-else")
    await world.uploads.owned_by_a_record(owned, "r-1")

    await sending([served(stored), served(owned)])

    assert world.channel.fetched == [PICTURE, PICTURE]
    assert await world.uploads.owner(owned) == (False, ROUTE_RECORD_MEDIA_KIND, "r-1")


async def test_with_no_conversations_store_a_send_names_only_an_ask_s_stored_image(
    monkeypatch: pytest.MonkeyPatch,
    sink_redis: Any,
    fake_redis: Any,
    fake_client_ctx: Any,
    register_channel: Any,
) -> None:
    channel = register_channel(_CHANNEL, FetchingChannel())
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    unknown = media_id("u")

    await _notify([served(stored)])
    with pytest.raises(BadRequestError, match=f"^media {unknown} is unknown, expired or not yours$"):
        await _notify([served(unknown)])

    assert channel.fetched == [PICTURE]
    assert len(channel.sends) == len(await read_notifications(_ACTING, deployment_wide=True)) == 1


@pytest.mark.parametrize("sending", _CHANNEL_SENDS)
async def test_a_send_whose_record_write_fails_leaves_the_upload_the_principal_s_own(
    world: _World, monkeypatch: pytest.MonkeyPatch, sending: _Sending
) -> None:
    await world.routed()
    picture = media_id("p")
    await world.uploads.upload(picture, _ACTING)

    async def failing(self: object, *args: object, **kwargs: object) -> None:
        raise ConnectionError("the record store is gone")

    monkeypatch.setattr(ConversationRecordStore, "begin_send_record", failing)
    with pytest.raises(ConnectionError):
        await sending([served(picture)])

    assert world.channel.sends == world.channel.delivered == []
    assert await world.uploads.left_as_uploaded(picture, _ACTING)


class _NoTargetChannel(FetchingChannel):
    """A channel with no target: it refuses every address."""

    def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        raise ChannelAddressError("no target")


async def test_a_notification_to_an_address_its_channel_refuses_raises_the_channel_s_refusal(
    world: _World, register_channel: Any
) -> None:
    await world.routed()
    channel = register_channel("nowhere", _NoTargetChannel())

    with pytest.raises(ChannelAddressError, match="no target"):
        await notify_user(ChannelNotification(message="hello"), channel="nowhere")

    assert channel.sends == []
