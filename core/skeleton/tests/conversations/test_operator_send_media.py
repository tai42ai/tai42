"""The media an operator's send names: a pending upload of the operator's becomes the sent record's before the channel
is handed it, an id no write may take refuses the send, and a file the claim rule does not govern is sent as it is."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.channels import ReplyOption
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX

from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.record_write import RecordWriteMixin
from tai42_skeleton.conversations.settings import conversations_settings
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import operator_send as operator_send_module
from tai42_skeleton.conversations.turn.message_media import ROUTE_RECORD_MEDIA_KIND
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.settings.media_ingest import media_retention_settings

from .._deployment_settings import set_public_base_url
from .conftest import (
    FakeManager,
    _all_record_ids,
    _channel_route,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    echo,
)
from .fetched_media import (
    PICTURE,
    FetchingChannel,
    Uploads,
    configured_media_store,
    image,
    media_id,
    served,
    stored_ask_image,
    uploads_of,
)

_BASE = "https://box.example/tai"
_ADDRESS = "+15550002222"
_OPERATOR = "op-1"


@dataclass
class _Line:
    """The line's route served by its manager, and the channel its messages go out on."""

    manager: FakeManager
    channel: FetchingChannel
    uploads: Uploads

    async def send(self, **rich: Any) -> str:
        [route] = (await self.manager.list_routes())[0].values()
        message_id = await operator_send_module.operator_send(
            route=route,
            thread_id=f"bridge:{route.route_name}:{_ADDRESS}",
            client_address=_ADDRESS,
            text="here it is",
            operator_principal=_OPERATOR,
            **rich,
        )
        await _settle()
        return message_id


@pytest.fixture
async def line(conversations_env: Any, monkeypatch: pytest.MonkeyPatch, fake_client_ctx: Any) -> AsyncIterator[_Line]:
    set_public_base_url(monkeypatch, _BASE)
    configured_media_store(monkeypatch, fake_client_ctx)
    for name in ("tool-line", "line"):
        conversations_env.seed_route(name)
    channel = FetchingChannel()
    manager = FakeManager(_tool_channel_route())
    _wire(monkeypatch, manager, channel)
    async with uploads_of(monkeypatch, manager) as uploads:
        yield _Line(manager, channel, uploads)


async def test_a_fresh_upload_an_operator_sends_is_served_to_the_channel_that_fetches_it(line):
    picture, banner = media_id("p"), media_id("b")
    await line.uploads.upload(picture, _OPERATOR)
    await line.uploads.upload(banner, _OPERATOR)

    await line.send(
        media=[image(f"{_BASE}{MEDIA_ROUTE_PREFIX}{picture}")],
        header=served(banner),
        options=[ReplyOption(text="Ok")],
    )

    assert line.channel.fetched == [PICTURE, PICTURE]


async def test_a_sent_upload_is_the_sent_record_s_and_lives_past_the_pending_horizon(line):
    picture, banner = media_id("p"), media_id("b")
    await line.uploads.upload(picture, _OPERATOR)
    await line.uploads.upload(banner, _OPERATOR)

    message_id = await line.send(media=[served(picture)], header=served(banner), options=[ReplyOption(text="Ok")])

    pending_ends = time.time() + media_retention_settings().pending_ttl_seconds
    assert conversations_settings().answer_retention_ttl_seconds > media_retention_settings().pending_ttl_seconds
    for named in (picture, banner):
        assert await line.uploads.owner(named) == (False, ROUTE_RECORD_MEDIA_KIND, message_id)
        horizon = await line.manager.media_meta.score(named)
        assert horizon is not None
        assert horizon > pending_ends


async def test_a_sent_upload_is_in_the_next_turn_s_line(line, monkeypatch):
    seen: list[Any] = []

    def answering(kwargs: dict[str, Any]) -> Any:
        seen.append(kwargs["turn"]["lines"])
        return echo(kwargs)

    _wire_tool(monkeypatch, answering)
    picture = media_id("p")
    await line.uploads.upload(picture, _OPERATOR)

    await line.send(media=[served(picture)])
    await intake_module.accept(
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
    picture, banner = media_id("p"), media_id("b")
    await line.uploads.upload(picture, _OPERATOR)
    await line.uploads.upload(banner, _OPERATOR)
    settle = InboundMediaMetaStore.settle
    missed: list[str] = []

    async def missing_the_first_of_each(self: InboundMediaMetaStore, media_id: str, **claim: Any) -> int:
        if media_id not in missed:
            missed.append(media_id)
            raise ConnectionError("the media store is gone")
        return await settle(self, media_id, **claim)

    monkeypatch.setattr(InboundMediaMetaStore, "settle", missing_the_first_of_each)

    message_id = await line.send(media=[served(picture)], header=served(banner), options=[ReplyOption(text="Ok")])

    assert missed == [picture, banner]
    assert line.channel.fetched == [PICTURE, PICTURE]
    for named in (picture, banner):
        assert (await line.uploads.meta(named)).bound_record_id == message_id


@pytest.mark.parametrize("named", ["another's", "unknown", "expired"])
@pytest.mark.parametrize("place", ["media", "header"])
async def test_an_id_the_operator_may_not_take_refuses_the_send_with_nothing_written_or_sent(line, named, place):
    mine, refused = media_id("m"), media_id("r")
    await line.uploads.upload(mine, _OPERATOR)
    await line.uploads.refused(named, refused, _OPERATOR)
    rich = (
        {"media": [served(mine), served(refused)]}
        if place == "media"
        else {"media": [served(mine)], "header": served(refused), "options": [ReplyOption(text="Ok")]}
    )

    with pytest.raises(BadRequestError, match=f"^media {refused} is unknown, expired or not yours$"):
        await line.send(**rich)

    assert await _all_record_ids(_store()) == []
    assert line.channel.sends == []
    assert await line.uploads.left_as_uploaded(mine, _OPERATOR)


async def test_a_failed_record_write_leaves_the_upload_the_operator_s_own(line, monkeypatch):
    picture = media_id("p")
    await line.uploads.upload(picture, _OPERATOR)

    async def failing_create(self: object, *args: object, **kwargs: object) -> str:
        raise ConnectionError("the record store is gone")

    with monkeypatch.context() as broken:
        broken.setattr(RecordWriteMixin, "create_record", failing_create)
        with pytest.raises(ConnectionError):
            await line.send(media=[served(picture)])

    assert await line.uploads.left_as_uploaded(picture, _OPERATOR)
    assert line.channel.sends == []
    message_id = await line.send(media=[served(picture)])
    assert (await line.uploads.meta(picture)).bound_record_id == message_id


@pytest.mark.parametrize("target_kind", ["tool", "agent"])
async def test_an_outside_url_is_sent_as_it_is_whatever_the_target(line, target_kind):
    if target_kind == "agent":
        line.manager._routes = {"line": _channel_route()}
    outside = [
        image("https://cdn.example/p.png"),
        image(f"https://other.example{MEDIA_ROUTE_PREFIX}{media_id('o')}"),
    ]

    await line.send(media=outside)

    assert line.channel.sends[0].media == outside


async def test_an_ask_s_stored_image_is_sent_claimed_by_nothing(line, monkeypatch, fake_redis, fake_client_ctx):
    stored = await stored_ask_image(monkeypatch, fake_redis, fake_client_ctx)
    picture = media_id("p")
    await line.uploads.upload(picture, _OPERATOR)

    message_id = await line.send(media=[served(stored), served(picture)])

    assert line.channel.fetched == [PICTURE, PICTURE]
    assert await line.manager.media_meta.get(stored) is None
    assert (await line.uploads.meta(picture)).bound_record_id == message_id
