"""An inbound emoji reaction, or its removal, is handed to the platform's reaction door and to nothing else."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.channels import MessageReactionIn
from tai42_contract.conversations import ReactionRateLimitedError, ThreadQueueOverflowError

import tai42_channel_whatsapp.inbound  # noqa: F401  (route registration side-effect)

from .conftest import (
    _CONTACT_KEY,
    _SEEN_KEY,
    _WAMID,
    PHONE_NUMBER_ID,
    WA_ID,
    FakeHttpx,
    FakeRedis,
    _params_envelope,
    _pending_intact,
    _seed_pending,
    signed_request,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")

_TARGET = "wamid.TARGET"
_VENDOR_ID = "US.13491208655302741918"


def _reaction(sender: dict[str, Any] | None = None, **reaction: Any) -> dict[str, Any]:
    """A reaction message on ``_TARGET`` as Meta posts it, from ``WA_ID`` unless ``sender`` names another."""
    sender = {"from": WA_ID} if sender is None else sender
    return {"id": _WAMID, **sender, "type": "reaction", "reaction": {"message_id": _TARGET, **reaction}}


async def test_a_reaction_is_handed_to_the_reaction_door(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    result = await handler(signed_request(_params_envelope(_reaction(emoji="👍"))))

    assert result.status_code == 200
    assert stub_app.conversations.accept_reaction_calls == [
        {
            "channel": "whatsapp",
            "our_identity": PHONE_NUMBER_ID,
            "client_address": WA_ID,
            "cap_key": WA_ID,
            "reaction": MessageReactionIn(
                event_id=_WAMID, emoji="👍", removed=False, participant=WA_ID, medium_message_id=_TARGET
            ),
        }
    ]
    assert stub_app.conversations.accept_calls == []


async def test_a_reaction_without_an_emoji_is_a_removal(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    result = await handler(signed_request(_params_envelope(_reaction())))

    assert result.status_code == 200
    (call,) = stub_app.conversations.accept_reaction_calls
    assert (call["reaction"].emoji, call["reaction"].removed) == (None, True)
    assert stub_app.conversations.accept_calls == []


async def test_a_blank_emoji_is_refused_and_the_claim_released(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    with pytest.raises(ValidationError, match="must be non-blank"):
        await handler(signed_request(_params_envelope(_reaction(emoji=""))))

    assert stub_app.conversations.accept_reaction_calls == []
    assert _SEEN_KEY not in fake_redis.store


async def test_a_reaction_that_names_no_message_is_no_unrouted_one(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    message = {"id": _WAMID, "from": WA_ID, "type": "reaction", "reaction": {"emoji": "👍"}}
    with pytest.raises(KeyError, match="message_id"):
        await handler(signed_request(_params_envelope(message)))

    assert _SEEN_KEY not in fake_redis.store


async def test_a_person_whose_number_is_withheld_is_named_by_the_vendors_id(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await handler(signed_request(_params_envelope(_reaction({"from_user_id": _VENDOR_ID}, emoji="👍"))))

    (call,) = stub_app.conversations.accept_reaction_calls
    assert (call["client_address"], call["cap_key"]) == (_VENDOR_ID, _VENDOR_ID)
    assert call["reaction"].participant == _VENDOR_ID


async def test_a_reaction_that_names_no_sender_is_refused_and_the_claim_released(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    with pytest.raises(ValidationError, match="participant"):
        await handler(signed_request(_params_envelope(_reaction({}, emoji="👍"))))

    assert stub_app.conversations.accept_reaction_calls == []
    assert _SEEN_KEY not in fake_redis.store


async def test_a_reaction_is_marked_read_and_its_sender_known(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await handler(signed_request(_params_envelope(_reaction(emoji="👍"))))

    assert [call["json"]["message_id"] for call in fake_httpx.typing_calls] == [_WAMID]
    assert _CONTACT_KEY in fake_redis.store


async def test_a_reaction_answers_no_pending_question(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await _seed_pending()

    await handler(signed_request(_params_envelope(_reaction(emoji="👍"))))

    assert channels.inbound_calls == []
    assert await _pending_intact(fake_redis)
    assert len(stub_app.conversations.accept_reaction_calls) == 1


async def test_a_reaction_already_handled_is_not_handed_over_again(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    for _ in range(2):
        result = await handler(signed_request(_params_envelope(_reaction(emoji="👍"))))
        assert result.status_code == 200

    assert len(stub_app.conversations.accept_reaction_calls) == 1


def _batch_with_a_text() -> dict[str, Any]:
    """One webhook holding a reaction, then a text message."""
    payload = _params_envelope(_reaction(emoji="👍"))
    payload["entry"][0]["changes"][0]["value"]["messages"].append(
        {"id": "wamid.TEXT", "from": WA_ID, "type": "text", "text": {"body": "hello"}}
    )
    return payload


@pytest.mark.parametrize(
    "error",
    [LookupError("no thread for this address"), ReactionRateLimitedError("over the rate cap")],
    ids=["no_route_or_thread", "over_the_cap"],
)
async def test_a_reaction_the_door_does_not_take_is_logged_and_done(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture, error
):
    stub_app.conversations.accept_reaction_error = error

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_batch_with_a_text()))

    assert result.status_code == 200
    assert fake_redis.store[_SEEN_KEY] == "done"
    assert any(_WAMID in record.getMessage() and str(error) in record.getMessage() for record in caplog.records)
    assert [call["text"] for call in stub_app.conversations.accept_calls] == ["hello"]
    assert stub_app.conversations.rejected_calls == []


async def test_any_other_failure_releases_the_reaction_for_the_redelivery_alone(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    stub_app.conversations.accept_reaction_error = ThreadQueueOverflowError("the thread's queue is full")
    with pytest.raises(ThreadQueueOverflowError):
        await handler(signed_request(_batch_with_a_text()))
    assert _SEEN_KEY not in fake_redis.store

    stub_app.conversations.accept_reaction_error = None
    result = await handler(signed_request(_batch_with_a_text()))

    assert result.status_code == 200
    assert len(stub_app.conversations.accept_reaction_calls) == 2
    assert [call["text"] for call in stub_app.conversations.accept_calls] == ["hello"]
