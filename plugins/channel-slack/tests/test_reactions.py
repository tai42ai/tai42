"""A person's emoji on a message, in through the Events API door and out through ``reactions.add``."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from starlette.requests import Request
from tai42_contract.channels import ChannelAddressError, ChannelInputError, MessageReaction, MessageReactionIn
from tai42_contract.conversations import ReactionRateLimitedError

from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.client import SlackCallError
from tai42_channel_slack.inbound.events import slack_inbound

from .conftest import (
    TEST_BOT_TOKEN,
    TEST_BOT_USER_ID,
    TEST_SIGNING_SECRET,
    TEST_WORKSPACE_ID,
    body_json,
    make_request,
    seed_correlation,
    signed_headers,
)

pytestmark = pytest.mark.usefixtures("slack_env", "connectors")

_CONVERSATION = "C0OUTSIDE"
_MESSAGE_TS = "1712345679.000200"
_DEDUPE_KEY = "channel:slack:event:Ev001"


def _item(**overrides: Any) -> dict[str, Any]:
    return {"type": "message", "channel": _CONVERSATION, "ts": _MESSAGE_TS, **overrides}


def _reaction(**overrides: Any) -> dict[str, Any]:
    return {
        "type": "reaction_added",
        "user": "U012345",
        "reaction": "thumbsup",
        "item_user": TEST_BOT_USER_ID,
        "item": _item(),
        "event_ts": "1712345680.000300",
        **overrides,
    }


def _delivery(event: dict[str, Any], event_id: str = "Ev001") -> Request:
    body = json.dumps(
        {
            "type": "event_callback",
            "event_id": event_id,
            "authorizations": [{"team_id": TEST_WORKSPACE_ID}],
            "event": event,
        }
    ).encode()
    return make_request(body, signed_headers(body, TEST_SIGNING_SECRET))


@pytest.mark.parametrize(("event_type", "removed"), [("reaction_added", False), ("reaction_removed", True)])
async def test_a_reaction_on_a_message_reaches_the_reaction_door(event_type, removed, fake_redis, stub_conversations):
    response = await slack_inbound(_delivery(_reaction(type=event_type)))

    assert response.status_code == 200
    assert body_json(response) == {"status": "accepted"}
    assert stub_conversations.accept_reaction_calls == [
        {
            "channel": "slack",
            "our_identity": TEST_WORKSPACE_ID,
            "client_address": _CONVERSATION,
            "cap_key": _CONVERSATION,
            "reaction": MessageReactionIn(
                event_id="Ev001",
                emoji="thumbsup",
                removed=removed,
                participant="U012345",
                medium_message_id=_MESSAGE_TS,
            ),
        }
    ]
    assert stub_conversations.accept_calls == []


async def test_a_reaction_on_a_pending_question_never_reaches_the_ladder(fake_redis, channels, stub_conversations):
    key = f"channel:slack:corr:{TEST_WORKSPACE_ID}:{_CONVERSATION}:{_MESSAGE_TS}"
    seed_correlation(fake_redis, key, "http://gateway/api/interactions/callback/ticket-7")

    response = await slack_inbound(_delivery(_reaction()))

    assert body_json(response) == {"status": "accepted"}
    assert channels.inbound_calls == []
    assert key in fake_redis.store
    assert len(stub_conversations.accept_reaction_calls) == 1


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_reaction(user=TEST_BOT_USER_ID), id="the-bots-own"),
        pytest.param(_reaction(type="reaction_removed", user=TEST_BOT_USER_ID), id="the-bots-own-removal"),
        pytest.param(_reaction(item={"type": "file", "file": "F1"}), id="on-a-file"),
    ],
)
async def test_the_bots_own_reaction_and_one_on_another_item_are_ignored(event, fake_redis, stub_conversations):
    response = await slack_inbound(_delivery(event))

    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert stub_conversations.accept_reaction_calls == []


async def test_a_reaction_already_handled_is_handed_over_once(fake_redis, stub_conversations):
    await slack_inbound(_delivery(_reaction()))
    second = await slack_inbound(_delivery(_reaction()))

    assert body_json(second) == {"status": "duplicate"}
    assert len(stub_conversations.accept_reaction_calls) == 1


async def test_a_reaction_with_no_route_or_no_thread_is_logged_and_ignored(fake_redis, stub_conversations, caplog):
    stub_conversations.accept_reaction_error = LookupError("no thread")

    with caplog.at_level(logging.DEBUG, logger="tai42_channel_slack"):
        response = await slack_inbound(_delivery(_reaction()))

    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert _DEDUPE_KEY in fake_redis.store
    (record,) = [record for record in caplog.records if _CONVERSATION in record.getMessage()]
    assert record.levelno == logging.DEBUG


async def test_a_reaction_over_the_cap_is_warned_of_and_the_next_event_handled(fake_redis, stub_conversations, caplog):
    stub_conversations.accept_reaction_error = ReactionRateLimitedError("over their rate cap of 5/hour")

    with caplog.at_level(logging.WARNING, logger="tai42_channel_slack"):
        response = await slack_inbound(_delivery(_reaction()))

    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert _DEDUPE_KEY in fake_redis.store
    (record,) = [record for record in caplog.records if "Ev001" in record.getMessage()]
    assert record.levelno == logging.WARNING
    assert "over their rate cap of 5/hour" in record.getMessage()

    stub_conversations.accept_reaction_error = None
    following = await slack_inbound(_delivery(_reaction(), event_id="Ev002"))
    assert body_json(following) == {"status": "accepted"}


async def test_any_other_raise_frees_the_event_for_slacks_retry(fake_redis, stub_conversations):
    stub_conversations.accept_reaction_error = RuntimeError("store down")

    with pytest.raises(RuntimeError, match="store down"):
        await slack_inbound(_delivery(_reaction()))
    assert _DEDUPE_KEY not in fake_redis.store

    stub_conversations.accept_reaction_error = None
    response = await slack_inbound(_delivery(_reaction()))
    assert body_json(response) == {"status": "accepted"}
    assert len(stub_conversations.accept_reaction_calls) == 2


async def test_a_reaction_naming_no_conversation_is_logged_and_ignored(fake_redis, stub_conversations, caplog):
    with caplog.at_level(logging.WARNING, logger="tai42_channel_slack"):
        response = await slack_inbound(_delivery(_reaction(item=_item(channel=None))))

    assert body_json(response) == {"status": "ignored"}
    assert stub_conversations.accept_reaction_calls == []
    assert any("Ev001" in record.getMessage() and "no channel" in record.getMessage() for record in caplog.records)


async def test_a_reaction_naming_no_message_raises_for_slacks_retry(fake_redis, stub_conversations):
    with pytest.raises(ValueError, match="no message ts"):
        await slack_inbound(_delivery(_reaction(item=_item(ts=None))))

    assert stub_conversations.accept_reaction_calls == []
    assert _DEDUPE_KEY not in fake_redis.store


def _outgoing(sender_identity: str = TEST_WORKSPACE_ID) -> MessageReaction:
    return MessageReaction(
        recipient=_CONVERSATION, sender_identity=sender_identity, medium_message_id=_MESSAGE_TS, emoji="thumbsup"
    )


async def test_an_emoji_goes_on_the_participants_message_as_the_named_workspace(http_script):
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await SlackChannel().react_to_message(_outgoing())

    (request,) = http_script.requests
    assert str(request.url) == "https://slack.com/api/reactions.add"
    assert request.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    assert json.loads(request.content) == {"channel": _CONVERSATION, "name": "thumbsup", "timestamp": _MESSAGE_TS}


@pytest.mark.parametrize(
    ("error", "raised"), [("invalid_name", ChannelInputError), ("message_not_found", SlackCallError)]
)
async def test_a_refused_emoji_is_the_askers_and_any_other_refusal_a_failed_delivery(http_script, error, raised):
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": error}))

    with pytest.raises(raised, match=error):
        await SlackChannel().react_to_message(_outgoing())


async def test_an_emoji_as_a_workspace_with_no_connection_is_refused_nothing_sent(http_script):
    with pytest.raises(ChannelAddressError, match="T0UNKNOWN"):
        await SlackChannel().react_to_message(_outgoing(sender_identity="T0UNKNOWN"))

    assert http_script.requests == []
