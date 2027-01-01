"""A reaction out: the emoji an asker puts on the participant's message a record holds, on the record's channel."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from tai42_contract.channels import ChannelDeliveryError, ChannelInputError, MessageReaction
from tai42_contract.conversations import ConversationRoute
from tai42_contract.errors import OperationError, UnavailableError

from tai42_skeleton.conversations import sends as sends_module
from tai42_skeleton.conversations.route_connection import RouteConnectionRefusedError
from tai42_skeleton.operations.conversations import react_to_message
from tai42_skeleton.operations.errors import BadRequestError, NotFoundError, NotSupportedError, UpstreamError

from .conftest import FakeChannel, LuaEnv, _channel_route, _intake_record, conversations_router, create_record

_REACTION_PATH = "/api/conversations/{route_name}/messages/{message_id}/reaction"


class _ReactingChannel(FakeChannel):
    """A channel that takes message reactions, recording each, or raises ``refusal``."""

    supports_message_reactions = True

    def __init__(self) -> None:
        super().__init__()
        self.reactions: list[MessageReaction] = []
        self.refusal: Exception | None = None

    async def react_to_message(self, reaction: MessageReaction) -> None:
        if self.refusal is not None:
            raise self.refusal
        self.reactions.append(reaction)


@pytest.fixture
def channel(register_channel) -> _ReactingChannel:
    return register_channel("twilio", _ReactingChannel())


async def _hold(lua_env: LuaEnv, message_id: str = "m-1", **update: Any) -> None:
    """The ``line`` route holding the participant's message ``message_id``, its record changed by ``update``."""
    await lua_env.manager.put_route(_channel_route())
    record = _intake_record(message_id, f"in-{message_id}").model_copy(
        update={"inbound_message_id": "medium-1", **update}
    )
    await create_record(lua_env.store, record, route=_channel_route(), intake_token="tok")


async def _stored(lua_env: LuaEnv) -> dict[str, bytes]:
    """Every key the conversations stores hold, with its serialized value."""
    return {key: await lua_env.redis.dump(key) for key in await lua_env.redis.keys("*")}


async def test_the_channel_is_handed_the_record_s_message_and_nothing_is_recorded(lua_env, channel):
    await _hold(lua_env)
    before = await _stored(lua_env)

    assert await react_to_message("line", "m-1", "👍") == {"reacted": True}

    assert channel.reactions == [
        MessageReaction(
            recipient="+15550002222", sender_identity="+15550001111", medium_message_id="medium-1", emoji="👍"
        )
    ]
    assert channel.sends == []
    assert await _stored(lua_env) == before


async def test_a_record_with_no_medium_message_is_refused(lua_env, channel):
    await _hold(lua_env, inbound_message_id=None)

    with pytest.raises(BadRequestError, match=r"^message 'm-1' has no medium message to react to$"):
        await react_to_message("line", "m-1", "👍")

    assert channel.reactions == []


async def test_an_unknown_route_is_not_found(lua_env, channel):
    with pytest.raises(NotFoundError, match=r"^conversation route not found: 'line'$"):
        await react_to_message("line", "m-1", "👍")


async def test_a_record_the_route_does_not_hold_is_not_found(lua_env, channel):
    await _hold(lua_env)
    await lua_env.manager.put_route(_channel_route("other", "+15550009999"))

    for route_name, message_id in (("line", "m-2"), ("other", "m-1")):
        with pytest.raises(NotFoundError, match=rf"^conversation record not found: '{message_id}'$"):
            await react_to_message(route_name, message_id, "👍")

    assert channel.reactions == []


async def test_a_channel_without_message_reactions_is_not_supported(lua_env, register_channel):
    register_channel("twilio", FakeChannel())
    await _hold(lua_env)

    with pytest.raises(NotSupportedError, match=r"^channel 'twilio' does not support message reactions$"):
        await react_to_message("line", "m-1", "👍")


@pytest.mark.usefixtures("register_channel")
async def test_a_channel_no_longer_registered_is_refused(lua_env):
    await _hold(lua_env)

    with pytest.raises(BadRequestError, match=r"^unknown channel: 'twilio'$"):
        await react_to_message("line", "m-1", "👍")


async def test_a_blank_emoji_is_refused(lua_env, channel):
    await _hold(lua_env)

    with pytest.raises(BadRequestError, match=r"^emoji must be a non-blank string$"):
        await react_to_message("line", "m-1", " ")

    assert channel.reactions == []


@pytest.mark.parametrize(
    ("refusal", "answer", "extra"),
    [
        (ChannelInputError("REACTION_INVALID"), BadRequestError, None),
        (ChannelDeliveryError("slow down", retryable=True, retry_after=3.0), UnavailableError, {"retry_after": 3.0}),
        (ChannelDeliveryError("unreachable", retryable=True), UnavailableError, None),
        (ChannelDeliveryError("chat not found"), UpstreamError, None),
    ],
)
async def test_what_the_channel_refuses_is_answered_as_a_notification_s_is(
    lua_env, channel, refusal: Exception, answer: type[OperationError], extra: dict[str, float] | None
):
    await _hold(lua_env)
    channel.refusal = refusal

    with pytest.raises(answer) as refused:
        await react_to_message("line", "m-1", "👍")

    assert refused.value.message == str(refusal)
    assert (refused.value.extra or None) == extra


# -- the route's sender is read before the channel is called ------------------


async def test_an_owner_who_may_no_longer_use_the_connection_is_refused(lua_env, channel, monkeypatch):
    await _hold(lua_env)
    await lua_env.manager.put_route(_channel_route().model_copy(update={"connection_id": "c-1"}))
    asked: list[tuple[str, str]] = []

    async def _refuse(connection_id: str, owner: str) -> None:
        asked.append((connection_id, owner))
        raise RouteConnectionRefusedError("connection c-1 is not yours")

    monkeypatch.setattr(sends_module, "read_route_connection", _refuse)

    with pytest.raises(UpstreamError, match=r"^connection c-1 is not yours$"):
        await react_to_message("line", "m-1", "👍")

    assert asked == [("c-1", "svc")]
    assert channel.reactions == []


@pytest.mark.parametrize(
    ("route", "refusal"),
    [
        (
            _channel_route(channel="telegram"),
            "route line answers on channel:telegram now, not on channel:twilio",
        ),
        (
            _channel_route(our_identity="+15550009999"),
            "route line answers for +15550009999 now; the send was begun as +15550001111",
        ),
    ],
    ids=["another-channel", "another-account"],
)
async def test_a_route_that_moved_since_the_message_is_refused(
    lua_env, channel, route: ConversationRoute, refusal: str
):
    await _hold(lua_env)
    await lua_env.manager.put_route(route)

    with pytest.raises(UpstreamError) as refused:
        await react_to_message("line", "m-1", "👍")

    assert refused.value.message == refusal
    assert channel.reactions == []


# -- the HTTP door ------------------------------------------------------------


@pytest.fixture
async def http(lua_env, channel) -> AsyncIterator[httpx.AsyncClient]:
    """A client of the reaction route, the ``line`` route holding the message ``m-1``."""
    await _hold(lua_env)
    served = Starlette(routes=[Route(_REACTION_PATH, conversations_router().react_to_message, methods=["POST"])])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=served), base_url="http://test") as client:
        yield client


async def test_the_route_answers_reacted(http, channel):
    response = await http.post("/api/conversations/line/messages/m-1/reaction", json={"emoji": "thumbsup"})

    assert response.status_code == 200
    assert response.json() == {"data": {"reacted": True}}
    assert [reaction.emoji for reaction in channel.reactions] == ["thumbsup"]


@pytest.mark.parametrize("body", [{}, {"emoji": None}, {"emoji": 1}, {"emoji": ""}, {"emoji": " "}, ["👍"]])
async def test_the_route_refuses_a_body_with_no_emoji(http, channel, body: object):
    response = await http.post("/api/conversations/line/messages/m-1/reaction", json=body)

    assert response.status_code == 400
    assert channel.reactions == []
