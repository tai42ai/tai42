"""The media a send outside a turn's reply names: a notification, an ask, and a channel plugin's own send.

On a route the acting principal's pending upload becomes the send record's before the channel is called, so the channel
that fetches it is served it. A send no record is written for (an address with no route, the in-app feed, the inbox, no
conversations store) names only a media the platform holds. An id refused leaves nothing written and nothing sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import ChannelAddress, ChannelAddressError, ChannelNotification, ReplyOption
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, FormData, InteractionResponse, MediaItem, MediaKind
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.channels import notify as notify_module
from tai42_skeleton.channels.notifications_sink import read_notifications
from tai42_skeleton.channels.notify import notify_user
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import sends as sends_module
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.sends import send_recorded
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.interactions import helper as helper_module
from tai42_skeleton.interactions import served_media
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.interactions.helper import ask
from tai42_skeleton.interactions.served_media import load_served_media
from tai42_skeleton.interactions.session_ask import (
    AnsweredAddress,
    SessionAskPlace,
    deliver_session_ask,
    draft_session_ask,
)
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import BadRequestError

from .._deployment_settings import set_public_base_url
from .._fakes.caller_identity import caller_identity, executing_as
from .._fakes.principal_rows import principal_rows
from .._interactions_store import await_add_event
from .conftest import LuaEnv, _channel_route, send_records
from .fetched_media import (
    FORM_SCHEMA,
    PICTURE,
    FetchingChannel,
    Uploads,
    image,
    media_id,
    picture_pages,
    served,
    stored_ask_image,
    uploads_of,
)

pytestmark = pytest.mark.usefixtures("_acting")

_CHANNEL = "twilio"
_ADDRESS = "+15550002222"
_IDENTITY = "+15550001111"
_ACTING = "alice"
_NO_RECORD = (
    "is a pending upload no record holds: a send no record is written for names only a media a record holds "
    "or an image an ask or a notification stored"
)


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


async def _answered_ask(channel: str | None, answer: Any, **question: Any) -> None:
    async def answering() -> None:
        store = InteractionStore(interactions_settings().key_prefix)
        async with helper_module.client_ctx(RedisClient, interactions_settings().redis) as redis:
            interaction_id, group_id = await await_add_event(redis, store)
            response = InteractionResponse(
                interaction_id=interaction_id, answer=answer, answered_by="alice", answered_at=datetime.now(UTC)
            )
            assert await store.record_answer(redis, response, group_id, reply_ttl=60) is True

    answerer = asyncio.create_task(answering())
    try:
        await ask("proceed?", channel=channel, recipient=None if channel is None else _ADDRESS, timeout=5, **question)
        await answerer
    finally:
        answerer.cancel()


async def _ask(media: Sequence[MediaItem]) -> None:
    await _answered_ask(_CHANNEL, "yes", media=list(media))


async def _ask_inbox(media: Sequence[MediaItem]) -> None:
    await _answered_ask(None, "yes", media=list(media))


async def _form_notification(media: Sequence[MediaItem]) -> None:
    pages = picture_pages(*(item.url for item in media))
    await notify_user(
        ChannelNotification(message="fill this in", recipient=_ADDRESS, schema=FORM_SCHEMA, pages=pages),
        channel=_CHANNEL,
    )


async def _form_ask(media: Sequence[MediaItem], channel: str | None = _CHANNEL) -> None:
    pages = picture_pages(*(item.url for item in media))
    await _answered_ask(channel, {"name": "Acme"}, answer_format="form", schema=FORM_SCHEMA, pages=pages)


async def _form_ask_inbox(media: Sequence[MediaItem]) -> None:
    await _form_ask(media, channel=None)


async def _plugin_send(media: Sequence[MediaItem]) -> None:
    await _recorded({"message": "here it is", "media": list(media)})


async def _plugin_form(media: Sequence[MediaItem]) -> None:
    pages = picture_pages(*(item.url for item in media))
    await _recorded({"message": "fill this in", "schema": FORM_SCHEMA, "pages": pages})


async def _recorded(content: dict[str, Any]) -> None:
    channel = sends_module.resolve_channel(_CHANNEL)

    await send_recorded(
        channel=_CHANNEL,
        our_identity=_IDENTITY,
        client_address=_ADDRESS,
        content=AnswerPart(**content),
        send=lambda: channel.notify(ChannelNotification(recipient=_ADDRESS, **content)),
    )


async def _session_form_ask(picture: MediaItem) -> None:
    place = SessionAskPlace(
        session_id="s-1",
        owner=_ACTING,
        identity="alice-key",
        fingerprint="",
        state_context=None,
        address=AnsweredAddress(_CHANNEL, _ADDRESS, _IDENTITY, "line"),
    )
    draft = await draft_session_ask(
        place,
        AskShape(question="proceed?", pages=picture_pages(picture.url)),
        answer_format="form",
        schema=FORM_SCHEMA,
        verifier=None,
        expiry_at=datetime.now(UTC) + timedelta(hours=1),
    )
    await deliver_session_ask(await draft.persist(), "s-1")


type _Sending = Callable[[Sequence[MediaItem]], Awaitable[None]]

_FORM_SENDS = [
    pytest.param(_form_notification, id="a notification's form"),
    pytest.param(_form_ask, id="an ask's form"),
    pytest.param(_plugin_form, id="a channel's own form"),
]

_CHANNEL_SENDS = [
    pytest.param(_notify, id="a notification"),
    pytest.param(_ask, id="an ask"),
    pytest.param(_plugin_send, id="a channel's own send"),
    *_FORM_SENDS,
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
    "sending",
    [
        *_CHANNEL_SENDS,
        pytest.param(_feed, id="the in-app feed"),
        pytest.param(_ask_inbox, id="the inbox"),
        pytest.param(_form_ask_inbox, id="the inbox's form"),
    ],
)
async def test_a_send_no_record_is_written_for_refuses_a_media_the_platform_does_not_hold(
    world: _World, sending: _Sending, case: str
) -> None:
    named = media_id("n")
    if case == "the principal's own":
        await world.uploads.upload(named, _ACTING)
    else:
        await world.uploads.refused(case, named, _ACTING)
    refusal = _NO_RECORD if case == "the principal's own" else "is unknown, expired or not yours"

    with pytest.raises(BadRequestError, match=f"^media {named} {refusal}$"):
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
    set_public_base_url(monkeypatch, "https://box.example")
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    unknown = media_id("u")

    await _notify([served(stored)])
    with pytest.raises(BadRequestError, match=f"^media {unknown} is unknown, expired or not yours$"):
        await _notify([served(unknown)])

    assert channel.fetched == [PICTURE]
    assert len(channel.sends) == len(await read_notifications(_ACTING, deployment_wide=True)) == 1


async def test_a_notification_s_record_keeps_its_media_as_the_caller_named_them(
    world: _World, monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> None:
    await world.routed()
    named = served(await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx))
    embedded = MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,iVBORw0KGgo=")

    await _notify([named], header=embedded)

    [record] = await send_records(world.lua)
    assert record.answer_parts is not None
    [part] = record.answer_parts
    assert (part.media, part.header) == ([named], embedded)
    [sent] = world.channel.sends
    assert sent.media is not None
    assert sent.header is not None
    assert sent.media[0].url == f"https://box.example{named.url}"
    assert sent.header.url.startswith(f"https://box.example{MEDIA_ROUTE_PREFIX}")


async def test_an_ask_s_record_carries_the_form_its_channel_was_sent(world: _World) -> None:
    await world.routed()
    pages = picture_pages("https://cdn.example/p.png")
    data = FormData(values={"name": "Acme"})

    await _answered_ask(_CHANNEL, {"name": "Acme"}, answer_format="form", schema=FORM_SCHEMA, pages=pages, data=data)

    [record] = await send_records(world.lua)
    assert record.answer_parts == [AnswerPart(message="proceed?", schema=FORM_SCHEMA, data=data, pages=pages)]


@pytest.fixture
def missed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The media whose settle is missed: the first one settled."""
    settle = InboundMediaMetaStore.settle
    missed: list[str] = []

    async def missing_the_first(self: InboundMediaMetaStore, named: str, **claim: Any) -> int:
        if not missed:
            missed.append(named)
            raise ConnectionError("the media store is gone")
        return await settle(self, named, **claim)

    monkeypatch.setattr(InboundMediaMetaStore, "settle", missing_the_first)
    return missed


@pytest.mark.parametrize("sending", _CHANNEL_SENDS)
async def test_a_claim_its_settle_missed_is_settled_by_the_channel_s_fetch(
    world: _World, missed: list[str], sending: _Sending
) -> None:
    await world.routed()
    picture = media_id("p")
    await world.uploads.upload(picture, _ACTING)

    await sending([served(picture)])

    assert missed == [picture]
    assert world.channel.fetched == [PICTURE]
    [record] = await send_records(world.lua)
    assert await world.uploads.owner(picture) == (False, ROUTE_RECORD_MEDIA_KIND, record.message_id)


async def test_a_session_s_form_sent_as_a_link_keeps_its_picture_where_the_claim_s_settle_was_missed(
    world: _World, monkeypatch: pytest.MonkeyPatch, missed: list[str]
) -> None:
    await world.routed()
    monkeypatch.setattr(world.channel, "supports_form_delivery", False)
    picture = media_id("p")
    await world.uploads.upload(picture, _ACTING)

    await _session_form_ask(served(picture))

    assert missed == [picture]
    [sent] = world.channel.delivered
    assert (sent.answer_format, sent.pages) == ("external", None)
    assert (await load_served_media(picture, max_bytes=None)).data == PICTURE
    [record] = await send_records(world.lua)
    assert await world.uploads.owner(picture) == (False, ROUTE_RECORD_MEDIA_KIND, record.message_id)


@pytest.mark.parametrize("routed", [True, False], ids=["on a route", "off every route"])
@pytest.mark.parametrize("sending", _FORM_SENDS)
async def test_a_form_s_picture_by_value_or_by_an_outside_url_is_sent_as_it_is(
    world: _World, sending: _Sending, routed: bool
) -> None:
    if routed:
        await world.routed()
    sources = ["data:image/png;base64,iVBORw0KGgo=", "https://cdn.example/p.png"]

    await sending([image(source) for source in sources])

    [sent] = [*world.channel.sends, *world.channel.delivered]
    assert sent.pages == picture_pages(*sources)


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

    async def resolve_address(self, recipient: str | None, sender_identity: str | None) -> ChannelAddress:
        raise ChannelAddressError("no target")


async def test_a_notification_to_an_address_its_channel_refuses_raises_the_channel_s_refusal(
    world: _World, register_channel: Any
) -> None:
    await world.routed()
    channel = register_channel("nowhere", _NoTargetChannel())

    with pytest.raises(ChannelAddressError, match="no target"):
        await notify_user(ChannelNotification(message="hello"), channel="nowhere")

    assert channel.sends == []
    assert await world.nothing_written()


@pytest.mark.parametrize("case", ["the principal's own", "another's"])
@pytest.mark.parametrize(
    "sending",
    [
        pytest.param(_notify, id="a notification"),
        pytest.param(_ask, id="an ask"),
        pytest.param(_form_notification, id="a notification's form"),
        pytest.param(_form_ask, id="an ask's form"),
    ],
)
async def test_a_send_of_an_upload_to_a_target_its_channel_refuses_raises_the_channel_s_refusal(
    world: _World, monkeypatch: pytest.MonkeyPatch, sending: _Sending, case: str
) -> None:
    await world.routed()
    monkeypatch.setattr(world.channel, "resolve_address", _NoTargetChannel().resolve_address)
    owner = _ACTING if case == "the principal's own" else "somebody-else"
    picture = media_id("p")
    await world.uploads.upload(picture, owner)

    with pytest.raises(ChannelAddressError, match=r"^no target$"):
        await sending([served(picture)])

    assert await world.nothing_written()
    assert await world.uploads.left_as_uploaded(picture, owner)
