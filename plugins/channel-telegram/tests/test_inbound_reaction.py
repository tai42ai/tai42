"""A ``message_reaction`` update: one reaction handed over per changed emoji, and the answer to Telegram."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from starlette.responses import Response
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import ReactionRateLimitedError

from tai42_channel_telegram.inbound import inbound

from .conftest import BOT_ID, make_inbound_request

_HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "s3cret_token"}
_FIRE = {"type": "emoji", "emoji": "🔥"}
_THUMB = {"type": "emoji", "emoji": "👍"}
_HEART = {"type": "emoji", "emoji": "❤"}


def _update(old: list[dict[str, Any]], new: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    """The update of the person 555, whose emoji on message 42 of chat 777 went from ``old`` to ``new``."""
    reaction = {
        "chat": {"id": 777, "type": "private"},
        "message_id": 42,
        "user": {"id": 555, "is_bot": False, "first_name": "Alice"},
        "date": 1798738287,
        "old_reaction": old,
        "new_reaction": new,
        **fields,
    }
    return {"update_id": 9, "message_reaction": reaction}


async def _post(update: dict[str, Any]) -> Response:
    return await inbound(make_inbound_request(update, headers=_HEADERS))


def _status(response: Response) -> tuple[int, str]:
    return response.status_code, json.loads(bytes(response.body))["data"]["status"]


def _handed_over(conversations: Any) -> list[tuple[str, str | None, bool]]:
    reactions = [call["reaction"] for call in conversations.accept_reaction_calls]
    return [(reaction.event_id, reaction.emoji, reaction.removed) for reaction in reactions]


async def test_an_emoji_put_on_a_message_is_one_reaction_and_no_message(
    http_recorder, fake_redis, conversations, channels
):
    assert _status(await _post(_update([], [_FIRE]))) == (200, "accepted")
    assert conversations.accept_reaction_calls == [
        {
            "channel": "telegram",
            "our_identity": BOT_ID,
            "client_address": "777",
            "cap_key": "777",
            "reaction": MessageReactionIn(
                event_id="9:🔥:added", emoji="🔥", removed=False, participant="555", medium_message_id="42"
            ),
        }
    ]
    assert conversations.accept_calls == []
    assert channels.inbound_calls == []
    assert http_recorder.requests == []


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ([_FIRE], [], [("9:🔥:removed", "🔥", True)]),
        ([_FIRE], [_THUMB], [("9:🔥:removed", "🔥", True), ("9:👍:added", "👍", False)]),
        ([_FIRE], [_FIRE, _THUMB, _HEART], [("9:👍:added", "👍", False), ("9:❤:added", "❤", False)]),
        ([_FIRE, _THUMB], [_THUMB, _FIRE], []),
        ([], [{"type": "custom_emoji", "custom_emoji_id": "5368"}], [("9:5368:added", "5368", False)]),
        ([], [{"type": "paid"}], [("9:paid:added", None, False)]),
    ],
    ids=["taken off", "replaced", "the kept one is no change", "two equal lists", "custom", "paid"],
)
async def test_each_changed_emoji_is_a_reaction_of_its_own(
    fake_redis, conversations, old: list[dict[str, Any]], new: list[dict[str, Any]], expected: list[Any]
):
    assert _status(await _post(_update(old, new))) == (200, "accepted")
    assert _handed_over(conversations) == expected


async def test_an_anonymous_persons_reaction_names_the_chat_they_react_as(fake_redis, conversations):
    update = _update([], [_FIRE], actor_chat={"id": -100123, "type": "supergroup"})
    del update["message_reaction"]["user"]
    assert _status(await _post(update)) == (200, "accepted")
    (call,) = conversations.accept_reaction_calls
    assert call["reaction"].participant == "-100123"


async def test_a_handled_update_delivered_again_hands_nothing_over(fake_redis, conversations):
    await _post(_update([], [_FIRE]))
    assert _status(await _post(_update([], [_FIRE]))) == (200, "ignored")
    assert len(conversations.accept_reaction_calls) == 1


async def test_a_reaction_with_no_route_or_thread_is_logged_and_ignored(fake_redis, conversations, caplog):
    conversations.accept_reaction_error = LookupError("no thread")
    with caplog.at_level(logging.WARNING, logger="tai42_channel_telegram"):
        assert _status(await _post(_update([], [_FIRE, _THUMB]))) == (200, "ignored")
    assert "no conversation route or thread" in caplog.text


async def test_a_reaction_over_the_cap_is_lost_and_the_others_go_in(
    fake_redis, conversations, caplog, monkeypatch: pytest.MonkeyPatch
):
    accept_reaction = conversations.accept_reaction

    async def capped(**call: Any) -> None:
        if call["reaction"].emoji == "🔥":
            raise ReactionRateLimitedError("over the cap")
        await accept_reaction(**call)

    monkeypatch.setattr(conversations, "accept_reaction", capped)
    with caplog.at_level(logging.WARNING, logger="tai42_channel_telegram"):
        assert _status(await _post(_update([], [_FIRE, _THUMB]))) == (200, "accepted")
    assert "9:🔥:added" in caplog.text
    assert _handed_over(conversations) == [("9:👍:added", "👍", False)]
    # The update is handled: a repeat does not bring the lost one back.
    assert _status(await _post(_update([], [_FIRE, _THUMB]))) == (200, "ignored")


async def test_any_other_raise_ends_the_update_and_the_redelivery_hands_every_emoji_over_again(
    fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    accept_reaction = conversations.accept_reaction

    async def broken(**call: Any) -> None:
        await accept_reaction(**call)
        if call["reaction"].emoji == "👍":
            raise RuntimeError("redis down")

    monkeypatch.setattr(conversations, "accept_reaction", broken)
    update = _update([], [_FIRE, _THUMB, _HEART])
    with pytest.raises(RuntimeError, match="redis down"):
        await _post(update)
    first = _handed_over(conversations)
    assert [event_id for event_id, _, _ in first] == ["9:🔥:added", "9:👍:added"]

    monkeypatch.setattr(conversations, "accept_reaction", accept_reaction)
    conversations.accept_reaction_calls.clear()
    assert _status(await _post(update)) == (200, "accepted")
    assert _handed_over(conversations) == [*first, ("9:❤:added", "❤", False)]


async def test_a_reaction_without_a_message_id_is_rejected(fake_redis, conversations):
    response = await _post(_update([], [_FIRE], message_id=None))
    assert response.status_code == 400
    assert json.loads(bytes(response.body)) == {"error": "message carries no integer message_id"}
    assert conversations.accept_reaction_calls == []


async def test_a_reaction_without_a_chat_id_is_ignored(fake_redis, conversations):
    assert _status(await _post(_update([], [_FIRE], chat={}))) == (200, "ignored")
    assert conversations.accept_reaction_calls == []


async def test_a_reaction_of_an_unknown_type_raises(fake_redis, conversations):
    with pytest.raises(ValueError, match="unknown type 'sticker'"):
        await _post(_update([], [{"type": "sticker"}]))
    assert conversations.accept_reaction_calls == []
