"""An option button's tap: the answer it gives, the message it enters as, and the line of a question that is over."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from tai42_contract.channels import InboundAnswerOutcome

from tai42_channel_slack.blocks import REPLY_ACTION_PREFIX, SELECT_ACTION_PREFIX, encode_reply_value
from tai42_channel_slack.client import SlackCallError
from tai42_channel_slack.correlation import release_question, store_correlation, thread_key
from tai42_channel_slack.inbound.option_tap import option_tapped

from .conftest import TEST_WORKSPACE_ID, body_json, make_bot

pytestmark = pytest.mark.usefixtures("slack_env")

# On no recipient list: whoever is asked in a conversation answers there.
_CHANNEL = "C0ELSEWHERE"
_MESSAGE_TS = "123.456"
_KEY = thread_key(TEST_WORKSPACE_ID, _CHANNEL, _MESSAGE_TS)


async def _ask(key: str = _KEY) -> None:
    await store_correlation(key, "http://gateway/callback/1", "int-1", datetime.now(UTC) + timedelta(minutes=10))


def _tap(action_id: str, value: str | None, **container: Any) -> dict[str, Any]:
    action = {"action_id": action_id, "type": "button", "action_ts": "1700.1"}
    if value is not None:
        action["value"] = value
    return {
        "type": "block_actions",
        "team": {"id": TEST_WORKSPACE_ID},
        "user": {"id": "U0PARTICIPANT"},
        "container": {"type": "message", "message_ts": _MESSAGE_TS, "channel_id": _CHANNEL, **container},
        "actions": [action],
    }


def _select(value: str | None = "blue", **container: Any) -> dict[str, Any]:
    return _tap(f"{SELECT_ACTION_PREFIX}1", value, **container)


def _reply(text: str, option_id: str | None) -> dict[str, Any]:
    return _tap(f"{REPLY_ACTION_PREFIX}0", encode_reply_value(text, option_id))


async def test_a_question_option_answers_it_from_a_conversation_on_no_recipient_list(
    fake_redis, channels, stub_conversations
):
    await _ask()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await option_tapped(make_bot(), _select())

    assert body_json(response) == {"status": "forwarded"}
    (call,) = channels.inbound_calls
    assert call.correlation_key == _KEY
    assert call.answer == "blue"
    assert call.bridge.our_identity == TEST_WORKSPACE_ID
    assert call.bridge.client_address == _CHANNEL
    assert call.bridge.provider_message_id == "1700.1"
    assert call.bridge.medium_message_id is None
    assert call.bridge.reply_to_medium_message_id == _MESSAGE_TS
    assert stub_conversations.accept_calls == []


async def test_a_tap_on_a_question_that_is_over_is_told_so_in_its_conversation(
    fake_redis, http_script, channels, stub_conversations
):
    await _ask()
    await release_question("int-1")
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    response = await option_tapped(make_bot(), _select())

    assert response.status_code == 200
    (request,) = http_script.requests
    assert request.url.path == "/api/chat.postEphemeral"
    line = "This question is no longer available."
    assert json.loads(request.content) == {
        "channel": _CHANNEL,
        "user": "U0PARTICIPANT",
        "text": line,
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": line, "verbatim": True}}],
        "parse": "none",
    }
    assert channels.inbound_calls == []
    assert stub_conversations.accept_calls == []


async def test_a_question_of_another_conversation_with_the_same_ts_is_not_answered(
    fake_redis, http_script, channels, stub_conversations
):
    await _ask(thread_key(TEST_WORKSPACE_ID, "C0OTHER", _MESSAGE_TS))
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await option_tapped(make_bot(), _select())

    assert channels.inbound_calls == []


async def test_a_line_slack_refuses_to_show_fails_loudly(fake_redis, http_script):
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "user_not_in_channel"}))

    with pytest.raises(SlackCallError, match="user_not_in_channel"):
        await option_tapped(make_bot(), _select())


@pytest.mark.parametrize(("option_id", "params"), [("opt-retry", {"reply_id": "opt-retry"}), (None, None)])
async def test_a_reply_option_with_no_question_enters_the_conversation(
    fake_redis, channels, stub_conversations, option_id: str | None, params: dict[str, str] | None
):
    response = await option_tapped(make_bot(), _reply("Retry it", option_id))

    assert body_json(response) == {"status": "accepted"}
    assert channels.inbound_calls == []
    (call,) = stub_conversations.accept_calls
    assert call["text"] == "Retry it"
    assert call["client_address"] == _CHANNEL
    assert call["params"] == params
    assert call["reply_to_medium_message_id"] == _MESSAGE_TS


async def test_a_reply_option_on_a_pending_question_answers_it_with_its_id(fake_redis, channels, stub_conversations):
    await _ask()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await option_tapped(make_bot(), _reply("Yes", "opt-yes"))

    assert body_json(response) == {"status": "forwarded"}
    (call,) = channels.inbound_calls
    assert call.answer == "Yes"
    assert call.bridge.params == {"reply_id": "opt-yes"}


@pytest.mark.parametrize("payload", [_select(None), _select(message_ts=None)])
async def test_a_tap_naming_no_value_or_no_message_is_ignored(
    fake_redis, http_script, channels, stub_conversations, payload: dict[str, Any]
):
    response = await option_tapped(make_bot(), payload)

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []
    assert channels.inbound_calls == []
    assert stub_conversations.accept_calls == []
