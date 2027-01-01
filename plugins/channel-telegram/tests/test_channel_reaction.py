"""An emoji put on a participant's message as the conversation's bot."""

from __future__ import annotations

import json

import httpx
import pytest
from tai42_contract.channels import ChannelAddressError, ChannelDeliveryError, ChannelInputError, MessageReaction

from tai42_channel_telegram.channel import TelegramChannel

from .conftest import BOT_ID


def _reaction(emoji: str = "👍", sender_identity: str = BOT_ID) -> MessageReaction:
    return MessageReaction(recipient="777", sender_identity=sender_identity, medium_message_id="42", emoji=emoji)


def _refusal(description: str) -> httpx.Response:
    return httpx.Response(400, json={"ok": False, "error_code": 400, "description": description})


def test_the_channel_says_it_supports_message_reactions():
    assert TelegramChannel.supports_message_reactions is True


async def test_the_emoji_goes_out_as_the_bot_the_reaction_names(http_recorder, connectors):
    connectors.connect("222", "222:other-token", "0b7e4b5e-1111-4a6b-9c55-000000000002")
    http_recorder.responder = lambda request: httpx.Response(200, json={"ok": True, "result": True})
    await TelegramChannel().react_to_message(_reaction(sender_identity="222"))
    (request,) = http_recorder.requests
    assert str(request.url) == "https://api.telegram.org/bot222:other-token/setMessageReaction"
    assert json.loads(request.content) == {
        "chat_id": 777,
        "message_id": 42,
        "reaction": [{"type": "emoji", "emoji": "👍"}],
    }


@pytest.mark.parametrize(
    "description", ["Bad Request: REACTION_INVALID", "Bad Request: invalid reaction type specified"]
)
async def test_an_emoji_telegram_refuses_is_an_input_error_in_its_words(http_recorder, description: str):
    http_recorder.responder = lambda request: _refusal(description)
    with pytest.raises(ChannelInputError, match=description):
        await TelegramChannel().react_to_message(_reaction("🧇"))


async def test_any_other_refusal_is_a_permanent_delivery_error(http_recorder):
    http_recorder.responder = lambda request: _refusal("Bad Request: message to react not found")
    with pytest.raises(ChannelDeliveryError, match="message to react not found") as excinfo:
        await TelegramChannel().react_to_message(_reaction())
    assert excinfo.value.retryable is False


async def test_a_bot_no_connection_serves_sends_nothing(http_recorder):
    with pytest.raises(ChannelAddressError, match="no connected Telegram bot has the id 333"):
        await TelegramChannel().react_to_message(_reaction(sender_identity="333"))
    assert http_recorder.requests == []
