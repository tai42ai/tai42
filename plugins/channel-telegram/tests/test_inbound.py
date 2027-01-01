"""The inbound webhook door: verification, bounds, scoping, and forward policy."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tai42_contract.channels import (
    AnswerForwardError,
    ChannelDelivery,
    ChannelDeliveryError,
    Correlation,
    InboundAnswerOutcome,
)
from tai42_contract.conversations import InboundRejectionReason
from tai42_contract.interactions import (
    IngestedMedia,
    MediaItem,
    MediaKind,
    MediaSourceReadError,
    MediaStoreUnavailableError,
    MediaTooLargeError,
    MediaTypeNotAllowedError,
)
from tai42_kit.interactions import MediaIngestOwn
from tai42_kit.net import MediaFetchError, UrlGuardError
from tai42_kit.settings import reset_all_settings

import tai42_channel_telegram.inbound_media as inbound_media_module
from tai42_channel_telegram.connections import Bot
from tai42_channel_telegram.correlation import (
    keep_ask_anchor,
    release_ask,
    scoped_correlation_key,
    telegram_correlation_store,
)
from tai42_channel_telegram.inbound import _CONTENT_LABELS, _SERVICE_MEMBERS, inbound

from .conftest import BOT_ID, CONNECTION_ID, StubConnectors, make_inbound_request

_CALLBACK = "https://example.test/api/interactions/callback/tkt"
_VALID_HEADERS = {"X-Telegram-Bot-Api-Secret-Token": "s3cret_token"}
_BOT = Bot(BOT_ID, "123456:test-token")


def _reply_update(
    chat_id: int = 777,
    replied_message_id: Any = 42,
    text: Any = "the blue one",
    username: str | None = None,
) -> dict[str, Any]:
    """A Telegram update carrying a ForceReply answer to a delivered question."""
    chat: dict[str, Any] = {"id": chat_id}
    if username is not None:
        chat["username"] = username
    message: dict[str, Any] = {
        "message_id": 1001,
        "chat": chat,
        "reply_to_message": {"message_id": replied_message_id},
    }
    if text is not None:
        message["text"] = text
    return {"update_id": 5, "message": message}


def _body(response: Any) -> dict[str, Any]:
    return json.loads(response.body)


def test_route_metadata(stub_app):
    sys.modules.pop("tai42_channel_telegram.inbound", None)
    importlib.import_module("tai42_channel_telegram.inbound")
    routes = [r for r in stub_app.http.routes if r.path == "/inbound/{bot_id}"]
    assert routes
    route = routes[-1]
    assert route.methods == ["POST"]
    assert route.authed is None
    assert route.tags == ["channels"]
    assert route.summary == "Telegram channel inbound webhook"


async def test_valid_reply_invokes_shared_ladder_and_acks_forwarded(http_recorder, fake_redis, channels):
    # The reply is handed to the ONE shared ladder with the anchor id as the
    # correlation key, the reply text as the answer, and the bridge context; a
    # FORWARDED outcome acks "forwarded".
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.channel_id == "telegram"
    assert call.correlation_key == "123456:777:42"  # the replied-to anchor scoped by the bot and its chat
    assert call.answer == "the blue one"
    assert call.bridge.channel_id == "telegram"
    assert call.bridge.our_identity == "123456"  # the bot's numeric id
    assert call.bridge.client_address == "777"
    assert call.bridge.cap_key == "777"
    assert call.bridge.provider_message_id == "123456:5"  # the bot and the update id
    assert call.bridge.medium_message_id == "1001"  # the reply's own message id
    assert call.bridge.bridge_text == "the blue one"
    # The plugin does not forward itself; the ladder owns that.
    assert http_recorder.requests == []


@pytest.mark.parametrize(("sender", "locale"), [({"language_code": "pt-br"}, "pt-BR"), ({}, None)])
async def test_an_answer_hands_the_ladder_the_senders_language(
    http_recorder, fake_redis, channels, sender: dict[str, str], locale: str | None
):
    _seed_options(fake_redis, ["red", "blue"])
    reply, tap = _reply_update(), _callback_update(data="1")
    reply["message"]["from"] = tap["callback_query"]["from"] = sender
    for update in (reply, tap):
        assert (await inbound(make_inbound_request(update, headers=_VALID_HEADERS))).status_code == 200

    assert [call.bridge.locale for call in channels.inbound_calls] == [locale, locale]


async def test_missing_wrong_and_wrong_length_secret_all_deny_identically(http_recorder, fake_redis):
    responses = [
        await inbound(make_inbound_request(_reply_update())),
        await inbound(make_inbound_request(_reply_update(), headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-tok"})),
        # A different LENGTH must not short-circuit the compare: both sides are
        # sha256-hashed to 32 bytes before compare_digest.
        await inbound(
            make_inbound_request(_reply_update(), headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret_token_longer"})
        ),
    ]
    assert [r.status_code for r in responses] == [401, 401, 401]
    assert len({bytes(r.body) for r in responses}) == 1
    assert http_recorder.requests == []


async def test_empty_env_secret_fails_closed(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET", "")
    reset_all_settings()
    response = await inbound(
        make_inbound_request(_reply_update(), headers={"X-Telegram-Bot-Api-Secret-Token": ""}),
    )
    assert response.status_code == 500
    assert _body(response) == {"error": "channel misconfigured"}
    assert http_recorder.requests == []


async def test_unset_secret_fails_closed(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CHANNEL_TELEGRAM_WEBHOOK_SECRET")
    reset_all_settings()
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 500
    assert _body(response) == {"error": "channel misconfigured"}


def _text_update(
    chat_id: int = 777,
    text: str = "hello bridge",
    update_id: int = 7,
    username: str | None = None,
    language_code: str | None = None,
):
    """A plain (non-reply) text update — a bridge message, not an answer."""
    chat: dict[str, Any] = {"id": chat_id}
    if username is not None:
        chat["username"] = username
    message: dict[str, Any] = {"message_id": 1001, "chat": chat, "text": text}
    if language_code is not None:
        message["from"] = {"id": chat_id, "language_code": language_code}
    return {"update_id": update_id, "message": message}


async def test_bridge_only_deployment_no_recipients_does_not_misconfigure(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A bridge-only deployment sets no recipient allowlist/default; a client message
    # still reaches the bridge instead of 500-ing on missing recipient config.
    monkeypatch.delenv("CHANNEL_TELEGRAM_DEFAULT_RECIPIENT")
    monkeypatch.delenv("CHANNEL_TELEGRAM_ALLOWED_RECIPIENTS")
    reset_all_settings()
    response = await inbound(make_inbound_request(_text_update(chat_id=555), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(conversations.accept_calls) == 1
    assert conversations.accept_calls[0]["client_address"] == "555"


async def test_oversized_body_413_bounded_while_streaming(http_recorder, fake_redis):
    request = make_inbound_request(
        headers=_VALID_HEADERS,
        chunks=[b"x" * 600_000, b"x" * 600_000, b"tail"],
    )
    response = await inbound(request)
    assert response.status_code == 413
    assert _body(response) == {"error": "payload too large"}
    # The cap fired mid-stream: the trailing chunk was never pulled.
    assert request.scope["_pending_body_messages"]
    assert http_recorder.requests == []


@pytest.mark.parametrize("raw", [b"not json", b"[1, 2, 3]"])
async def test_non_object_body_400(http_recorder, fake_redis, raw: bytes):
    response = await inbound(make_inbound_request(raw=raw, headers=_VALID_HEADERS))
    assert response.status_code == 400
    assert _body(response) == {"error": "body must be a JSON object"}
    assert http_recorder.requests == []


@pytest.mark.parametrize(
    "update",
    [
        {"update_id": 5},  # no message at all
        {"update_id": 5, "message": {"message_id": 1, "chat": "778", "text": "hi"}},  # chat is not an object
        {"update_id": 5, "message": {"message_id": 1, "chat": {"id": "abc"}, "text": "hi"}},  # chat id not numeric
        {"update_id": 5, "message": {"message_id": 1, "chat": {"id": 777}}},  # no text (nothing to bridge)
        _reply_update(text=None),  # reply without text (e.g. a photo)
    ],
)
async def test_out_of_scope_updates_are_acked_and_ignored(
    http_recorder, fake_redis, conversations, update: dict[str, Any]
):
    fake_redis.store["channel:telegram:corr:123456:777:42"] = _CALLBACK
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert http_recorder.requests == []
    assert fake_redis.store["channel:telegram:corr:123456:777:42"] == _CALLBACK
    assert conversations.accept_calls == []


async def test_uncorrelated_routed_message_reaches_bridge_with_verbatim_args(http_recorder, fake_redis, conversations):
    # A plain text message correlates to no question -> the bridge, with our_identity
    # = the bot's numeric id, client_address = the numeric chat id, id = the update id.
    response = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert http_recorder.requests == []  # bridge makes no forward call
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["channel"] == "telegram"
    assert call["our_identity"] == "123456"
    assert call["client_address"] == "777"
    assert call["text"] == "hello bridge"
    assert call["provider_message_id"] == "123456:7"
    assert call["medium_message_id"] == "1001"  # the message id a quote names
    assert call["locale"] is None  # no sender language_code on this update


async def test_bridge_maps_the_sender_language_code_to_the_turn_locale(http_recorder, fake_redis, conversations):
    response = await inbound(make_inbound_request(_text_update(language_code="pt-br"), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    assert conversations.accept_calls[0]["locale"] == "pt-BR"


async def test_inbound_bridges_and_makes_no_chat_action(http_recorder, fake_redis, conversations):
    # The inbound door bridges a processable message to a turn and makes no outbound
    # Bot API call itself: the working-on-it typing action is the turn's refresh loop's
    # job, driven by the channel's ``signal_working``, not the inbound path's.
    response = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1  # bridge reached
    assert http_recorder.requests == []  # no sendChatAction fired by inbound


async def test_uncorrelated_unrouted_message_is_acked_no_turn(http_recorder, fake_redis, conversations):
    # accept() raises when no route matches; the door acks (200) so Telegram stops
    # redelivering a permanently-unrouted address.
    conversations.accept_error = LookupError("no route")
    response = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert len(conversations.accept_calls) == 1


def _assert_one_unreadable_text_notice(conversations: Any) -> None:
    (rejected,) = conversations.rejected_calls
    assert rejected["channel_id"] == "telegram"
    assert rejected["recipient"] == "777"
    assert rejected["kind"] == "text"
    assert rejected["reason"] is InboundRejectionReason.UNREADABLE


async def test_a_blank_text_gets_one_unreadable_notice_and_no_turn(http_recorder, fake_redis, conversations):
    # A whitespace-only text is read as unreadable before any routing: one notice, an ack (200)
    # so Telegram stops redelivering, and no turn.
    response = await inbound(make_inbound_request(_text_update(text="   "), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    _assert_one_unreadable_text_notice(conversations)


async def test_a_blank_reply_to_a_pending_ask_gets_one_unreadable_notice_and_leaves_the_ask(
    http_recorder, fake_redis, conversations, channels
):
    # A blank ForceReply reply never reaches the answer ladder, so the pending ask is not claimed
    # and the user's next reply still answers it.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await inbound(make_inbound_request(_reply_update(text=" \n "), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert channels.inbound_calls == []
    assert conversations.accept_calls == []
    _assert_one_unreadable_text_notice(conversations)


async def test_pending_question_reply_resolves_ask_not_bridge(http_recorder, fake_redis, conversations, channels):
    # a ForceReply reply matching a pending question resolves the ask via the ladder
    # and never reaches the caller's fresh-turn bridge.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert len(channels.inbound_calls) == 1
    assert conversations.accept_calls == []  # the caller never bridges a resolved answer


async def test_expired_force_reply_falls_through_to_bridge(http_recorder, fake_redis, conversations, channels):
    # A ForceReply reply whose question expired is a correlation
    # miss: the ladder returns NO_CORRELATION and the CALLER bridges it as a fresh turn
    # (never a silent ignore).
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(channels.inbound_calls) == 1  # the ladder was consulted first
    assert http_recorder.requests == []  # bridge makes no forward call
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["client_address"] == "777"
    assert call["text"] == "the blue one"
    assert call["provider_message_id"] == "123456:5"
    assert call["medium_message_id"] == "1001"


async def test_bridge_client_address_is_numeric_chat_id_even_with_username(http_recorder, fake_redis, conversations):
    # A username on the chat never becomes the address — the numeric id does.
    response = await inbound(
        make_inbound_request(_text_update(chat_id=424242, username="ops_bot"), headers=_VALID_HEADERS)
    )
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    assert conversations.accept_calls[0]["client_address"] == "424242"


async def test_bridge_cap_key_is_the_attested_chat_id(http_recorder, fake_redis, conversations):
    # A provider channel attests the address, so the accountable turn-cap key it passes
    # is that same attested chat id — the cap key equals the client address.
    response = await inbound(make_inbound_request(_text_update(chat_id=555), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["cap_key"] == "555"
    assert call["cap_key"] == call["client_address"]


async def test_signature_failure_short_circuits_before_bridge(http_recorder, fake_redis, conversations):
    # Transport auth is first on every path: a bridge-shaped message with a bad
    # secret denies (401) and never reaches accept().
    response = await inbound(
        make_inbound_request(_text_update(), headers={"X-Telegram-Bot-Api-Secret-Token": "wrong-tok"})
    )
    assert response.status_code == 401
    assert conversations.accept_calls == []


async def test_bridge_transient_failure_propagates(http_recorder, fake_redis, conversations):
    # A non-route failure (e.g. an unavailable dependency) propagates -> 500 so
    # Telegram redelivers rather than dropping the message.
    conversations.accept_error = RuntimeError("redis down")
    with pytest.raises(RuntimeError, match="redis down"):
        await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))


async def test_bridge_message_without_update_id_is_rejected(http_recorder, fake_redis, conversations):
    # update_id is the bridge's idempotency key; a message lacking it is malformed
    # (400), never bridged without one.
    update = {"message": {"message_id": 1001, "chat": {"id": 777}, "text": "hi"}}
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 400
    assert _body(response) == {"error": "update carries no integer update_id"}
    assert conversations.accept_calls == []


@pytest.mark.parametrize("message_id", [None, "1001"], ids=["absent", "not-an-integer"])
async def test_message_without_integer_message_id_is_rejected(http_recorder, fake_redis, conversations, message_id):
    # The message id is the id a quote names; a message lacking it is malformed (400),
    # never bridged without one.
    message: dict[str, Any] = {"chat": {"id": 777}, "text": "hi"}
    if message_id is not None:
        message["message_id"] = message_id
    response = await inbound(make_inbound_request({"update_id": 5, "message": message}, headers=_VALID_HEADERS))
    assert response.status_code == 400
    assert _body(response) == {"error": "message carries no integer message_id"}
    assert conversations.accept_calls == []


def _park(target: Any, name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the first call of ``target.name`` until the test resumes it; returns (entered, resume)."""
    entered, resume = asyncio.Event(), asyncio.Event()
    original = getattr(target, name)

    async def parked(*args: Any, **kwargs: Any) -> Any:
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(target, name, parked)
    return entered, resume


async def test_a_refused_update_redelivered_while_the_first_is_handled_is_refused_503_and_notified_once(
    http_recorder, fake_redis, conversations, monkeypatch
):
    entered, resume = _park(conversations, "notify_inbound_rejected", monkeypatch)

    first = asyncio.ensure_future(inbound(make_inbound_request(_text_update(text="   "), headers=_VALID_HEADERS)))
    await entered.wait()
    second = await inbound(make_inbound_request(_text_update(text="   "), headers=_VALID_HEADERS))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 200
    assert len(conversations.rejected_calls) == 1
    third = await inbound(make_inbound_request(_text_update(text="   "), headers=_VALID_HEADERS))
    assert third.status_code == 200
    assert len(conversations.rejected_calls) == 1


async def test_a_text_redelivered_while_the_first_is_handled_is_refused_503_and_bridged_once(
    http_recorder, fake_redis, conversations, monkeypatch
):
    entered, resume = _park(conversations, "accept", monkeypatch)

    first = asyncio.ensure_future(inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS)))
    await entered.wait()
    second = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 200
    assert len(conversations.accept_calls) == 1


async def test_an_update_answered_non_2xx_is_handled_again_on_redelivery(http_recorder, fake_redis, conversations):
    unreadable = _text_update()
    del unreadable["message"]["message_id"]
    response = await inbound(make_inbound_request(unreadable, headers=_VALID_HEADERS))
    assert response.status_code == 400

    response = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1


async def test_ladder_bridged_outcome_acks_accepted(http_recorder, fake_redis, channels):
    # The ladder's BRIDGED outcome (the ask is gone / a hard mismatch — it already
    # bridged the reply internally) acks "accepted", the same wire a fresh-turn bridge
    # returns. The plugin passes the update id as the bridge's dedupe key.
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(channels.inbound_calls) == 1
    assert channels.inbound_calls[0].bridge.provider_message_id == "123456:5"  # the update id — dedupes a redelivery


async def test_ladder_bridged_kept_outcome_acks_accepted(http_recorder, fake_redis, channels):
    # The ladder's BRIDGED_KEPT outcome (a bridge-policy ask rejected the reply: the
    # correlation is KEPT and the reply was bridged as a digression turn) acks "accepted",
    # the same wire a released BRIDGE returns. Without the ack-map entry this reachable
    # outcome raised KeyError -> 500 -> provider redelivery loop.
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED_KEPT
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(channels.inbound_calls) == 1


async def test_ladder_forward_error_propagates_so_telegram_redelivers(http_recorder, fake_redis, channels):
    # A question whose own submit check failed surfaces as AnswerForwardError from the
    # ladder; the plugin lets it propagate (-> 500) so Telegram redelivers and re-runs the
    # ladder — the answer is never silently lost.
    channels.inbound_error = AnswerForwardError("the question's submit check failed: timed out")
    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))


async def test_ladder_retry_kept_outcome_acks_rejected(http_recorder, fake_redis, channels):
    # The ladder's RETRY_KEPT outcome (the door rejected a re-answerable ask; the
    # correlation is kept and the participant was told what's expected) acks "rejected".
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "rejected"}}
    assert len(channels.inbound_calls) == 1


async def test_ladder_reads_the_delivered_on_mismatch_off_the_store(http_recorder, fake_redis, channels):
    # End-to-end within the plugin: a delivered ask parks a correlation record carrying its
    # ``on_mismatch`` policy, and an off-format reply hands THAT store
    # to the shared ladder, which honours the policy it reads off the record.
    from tai42_contract.interactions.models import AnswerMismatchPolicy

    from tai42_channel_telegram.channel import TelegramChannel

    await TelegramChannel().deliver(
        ChannelDelivery(
            interaction_id="int-1",
            question="Yes or no?",
            answer_format="text",
            on_mismatch=AnswerMismatchPolicy.BRIDGE,
            callback_url=_CALLBACK,
            timeout_at=datetime.now(UTC) + timedelta(seconds=600),
            sensitive=False,
        )
    )

    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED_KEPT
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    entry = await call.store.get_correlation(call.correlation_key)
    assert entry is not None
    assert entry.on_mismatch is AnswerMismatchPolicy.BRIDGE


# --- inline-keyboard callback taps (select / suggested-reply / notify options) ---


def _callback_update(
    chat_id: int = 777,
    message_id: int = 42,
    data: Any = "1",
    update_id: int = 9,
    username: str | None = None,
    keyboard: list[list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """A Telegram update carrying an inline-keyboard button tap (callback_query).

    ``keyboard`` is the tapped message's ``reply_markup.inline_keyboard`` (rows of buttons);
    ``None`` leaves the message without one, as an inaccessible message arrives.
    """
    chat: dict[str, Any] = {"id": chat_id}
    if username is not None:
        chat["username"] = username
    message: dict[str, Any] = {"message_id": message_id, "chat": chat}
    if keyboard is not None:
        message["reply_markup"] = {"inline_keyboard": keyboard}
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": chat_id},
            "message": message,
            "data": data,
        },
    }


def _button(text: str, callback_data: str) -> dict[str, Any]:
    return {"text": text, "callback_data": callback_data}


def _seed_options(fake_redis: Any, options: list[str], message_id: int = 42, chat_id: int = 777) -> None:
    # The option side record is chat-scoped, exactly as the reader (get_options) looks
    # it up: {bot id}:{chat_id}:{message_id} (a Telegram message_id is unique only per chat). Plain
    # texts seed index-keyed records with no author-set id/description (the select /
    # suggested-reply ask shape); the wire token is the index.
    records = [
        {"callback_data": str(index), "text": text, "id": None, "description": None}
        for index, text in enumerate(options)
    ]
    fake_redis.store[f"channel:telegram:opts:{BOT_ID}:{chat_id}:{message_id}"] = json.dumps(records)


def _seed_option_records(fake_redis: Any, records: list[dict], message_id: int = 42, chat_id: int = 777) -> None:
    # Seed the side record with explicit StoredOption dumps (to exercise author-set ids /
    # descriptions and their carry-back as params on a bridged tap).
    fake_redis.store[f"channel:telegram:opts:{BOT_ID}:{chat_id}:{message_id}"] = json.dumps(records)


def _answered_callbacks(recorder: Any) -> list[httpx.Request]:
    return [r for r in recorder.requests if str(r.url).endswith("/answerCallbackQuery")]


async def test_select_tap_maps_index_to_text_and_resolves_via_ladder(http_recorder, fake_redis, channels):
    # A tap on a select button (callback_data = the index) maps back to the exact
    # option text via the side record and resolves through the ladder with the anchor
    # message id as the correlation key; the callback query is answered (spinner clears).
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_options(fake_redis, ["red", "blue"])
    response = await inbound(make_inbound_request(_callback_update(data="1"), headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.correlation_key == "123456:777:42"  # the anchor scoped by the bot and its chat
    assert call.answer == "blue"  # options[1]
    assert call.bridge.provider_message_id == "123456:9"  # the bot and the update id
    assert call.bridge.medium_message_id is None  # a tap is no message of the end user's
    assert len(_answered_callbacks(http_recorder)) == 1


async def test_notify_option_tap_bridges_on_correlation_miss(http_recorder, fake_redis, channels, conversations):
    # A notify-option tap has no pending ask: the ladder returns NO_CORRELATION and the
    # option text enters the conversation as a visitor message (a bridged turn).
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    _seed_options(fake_redis, ["a", "b", "c"])
    response = await inbound(make_inbound_request(_callback_update(data="2"), headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(channels.inbound_calls) == 1  # the ladder was consulted first
    assert len(conversations.accept_calls) == 1
    assert conversations.accept_calls[0]["text"] == "c"  # options[2]
    assert conversations.accept_calls[0]["client_address"] == "777"
    assert conversations.accept_calls[0]["medium_message_id"] is None


async def test_authored_id_tap_bridges_with_reply_id_and_description_params(
    http_recorder, fake_redis, channels, conversations
):
    # A tap whose wire token is an author-set id resolves to its option text, and on the
    # BRIDGE path (a notify option, no pending ask) carries the author-set id and the row's
    # description back as params.reply_id / params.reply_description.
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    _seed_option_records(
        fake_redis,
        [{"callback_data": "yes-1", "text": "Yes", "id": "yes-1", "description": "the affirmative"}],
    )
    response = await inbound(make_inbound_request(_callback_update(data="yes-1"), headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "Yes"  # resolved by the authored-id token, not an index
    assert call["params"] == {"reply_id": "yes-1", "reply_description": "the affirmative"}


async def test_answering_tap_forwards_reply_id_on_the_bridge_seam(http_recorder, fake_redis, channels):
    # A tap that ANSWERS a pending ask (FORWARDED) still hands the ladder the
    # author-set id via the InboundBridge params seam (the ladder claims the answer with
    # it); the answer text is the resolved option text.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_option_records(fake_redis, [{"callback_data": "yes-1", "text": "Yes", "id": "yes-1", "description": None}])
    response = await inbound(make_inbound_request(_callback_update(data="yes-1"), headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.answer == "Yes"
    assert call.bridge.params == {"reply_id": "yes-1"}


async def test_minted_option_tap_bridges_without_params(http_recorder, fake_redis, channels, conversations):
    # A tap on an option with no author-set id (a select/suggested-reply ask, or a plain
    # notify option) carries NO params on the bridge — there is nothing to echo back.
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    _seed_options(fake_redis, ["a", "b"])
    await inbound(make_inbound_request(_callback_update(data="1"), headers=_VALID_HEADERS))

    assert len(conversations.accept_calls) == 1
    assert conversations.accept_calls[0]["text"] == "b"
    assert conversations.accept_calls[0]["params"] is None


async def test_tap_with_no_option_record_bridges_the_tapped_label(http_recorder, fake_redis, channels, conversations):
    # A tap on a keyboard whose question is gone (the side record expired) is the user's message:
    # the tapped button's label, read off the query's own keyboard, bridges as a turn replying to
    # the keyboard's message. It never reaches the answer ladder, and carries no params (no
    # option record means no author-set id or description).
    keyboard = [[_button("Red", "0"), _button("Blue", "1")]]
    response = await inbound(
        make_inbound_request(_callback_update(data="1", keyboard=keyboard), headers=_VALID_HEADERS)
    )
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["text"] == "Blue"
    assert call["client_address"] == "777"
    assert call["medium_message_id"] is None
    assert call["reply_to_medium_message_id"] == "42"
    assert call["params"] is None
    assert conversations.rejected_calls == []
    # The callback query is still answered so the button spinner clears.
    assert len(_answered_callbacks(http_recorder)) == 1


@pytest.mark.parametrize("data", ["5", "-1", "abc", "²"])
async def test_tap_matching_no_live_option_bridges_the_tapped_label(
    http_recorder, fake_redis, channels, conversations, data: str
):
    # A token the live record does not hold (out of range, negative, non-numeric) is not an
    # answer: the tapped label bridges as a turn, and the live record is left as it was.
    _seed_options(fake_redis, ["only-one"])
    stored = fake_redis.store["channel:telegram:opts:123456:777:42"]
    keyboard = [[_button("only-one", "0")], [_button("Another", data)]]
    response = await inbound(
        make_inbound_request(_callback_update(data=data, keyboard=keyboard), headers=_VALID_HEADERS)
    )
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["text"] == "Another"
    assert call["reply_to_medium_message_id"] == "42"
    assert call["params"] is None
    assert fake_redis.store["channel:telegram:opts:123456:777:42"] == stored


@pytest.mark.parametrize(
    "keyboard",
    [
        pytest.param(None, id="inaccessible-message-no-keyboard"),
        pytest.param([[_button("Red", "0")]], id="no-button-carries-the-token"),
        pytest.param([[{"callback_data": "1"}]], id="button-without-text"),
        pytest.param([[_button("", "1")]], id="blank-label"),
        pytest.param("not-rows", id="malformed-keyboard"),
    ],
)
async def test_stale_tap_whose_label_cannot_be_read_sends_the_choice_unavailable_notice(
    http_recorder, fake_redis, channels, conversations, keyboard: Any
):
    # A stale tap whose button label the query does not carry is a choice that no longer exists:
    # the user gets the one choice-unavailable notice, no turn is made and the ask is untouched.
    response = await inbound(
        make_inbound_request(_callback_update(data="1", keyboard=keyboard), headers=_VALID_HEADERS)
    )
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert channels.inbound_calls == []
    assert conversations.accept_calls == []
    (rejected,) = conversations.rejected_calls
    assert rejected["channel_id"] == "telegram"
    assert rejected["recipient"] == "777"
    assert rejected["sender_identity"] == "123456"
    assert rejected["kind"] == "callback_query"
    assert rejected["reason"] is InboundRejectionReason.CHOICE_UNAVAILABLE
    assert len(_answered_callbacks(http_recorder)) == 1


async def test_live_tap_answers_by_its_record_not_the_keyboard_label(http_recorder, fake_redis, channels):
    # A tap whose token matches a live option answers with the stored option text, whatever the
    # keyboard's label reads.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_options(fake_redis, ["red", "blue"])
    keyboard = [[_button("Red label", "0"), _button("Blue label", "1")]]
    response = await inbound(
        make_inbound_request(_callback_update(data="1", keyboard=keyboard), headers=_VALID_HEADERS)
    )
    assert _body(response) == {"data": {"status": "forwarded"}}
    (call,) = channels.inbound_calls
    assert call.answer == "blue"


async def test_tap_with_empty_callback_data_is_acked_ignored(http_recorder, fake_redis, channels, conversations):
    # A query with an empty callback_data token is malformed: acked and ignored, never a
    # poison-tap redelivery loop.
    _seed_options(fake_redis, ["only-one"])
    keyboard = [[_button("only-one", "")]]
    response = await inbound(make_inbound_request(_callback_update(data="", keyboard=keyboard), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert channels.inbound_calls == []
    assert conversations.accept_calls == []
    assert conversations.rejected_calls == []


async def test_callback_answer_failure_does_not_fail_webhook(http_recorder, fake_redis, channels, caplog):
    # answerCallbackQuery failing (a non-200) is logged and swallowed — the tap still
    # resolves and the webhook still acks (never a 5xx that redelivers the whole update).
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_options(fake_redis, ["red", "blue"])
    http_recorder.responder = lambda request: (
        httpx.Response(500)
        if str(request.url).endswith("/answerCallbackQuery")
        else httpx.Response(200, json={"ok": True})
    )
    with caplog.at_level("WARNING"):
        response = await inbound(make_inbound_request(_callback_update(data="0"), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert any("answerCallbackQuery" in record.message for record in caplog.records)


# --- cross-chat isolation: a Telegram message_id is unique only PER CHAT ---


async def test_typed_reply_correlation_key_is_scoped_by_the_replying_chat(http_recorder, fake_redis, channels):
    # Two chats (888 and 999) can each hold a pending ask anchored on the SAME
    # message_id 42. A typed reply from chat 888 is handed to the ladder under ITS OWN
    # scoped key, so it can only ever resolve chat 888's ask.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    await inbound(make_inbound_request(_reply_update(chat_id=888, replied_message_id=42), headers=_VALID_HEADERS))
    assert len(channels.inbound_calls) == 1
    assert channels.inbound_calls[0].correlation_key == "123456:888:42"


async def test_callback_tap_correlation_key_is_scoped_by_the_tapping_chat(http_recorder, fake_redis, channels):
    # The same isolation on the tap path: a button tap from chat 888 on an anchor whose
    # message_id 42 is shared with another chat resolves under its own chat, never a bare 42 that
    # a same-id anchor in chat 999 would also match.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_options(fake_redis, ["red", "blue"], message_id=42, chat_id=888)
    await inbound(make_inbound_request(_callback_update(chat_id=888, message_id=42, data="1"), headers=_VALID_HEADERS))
    assert len(channels.inbound_calls) == 1
    assert channels.inbound_calls[0].correlation_key == "123456:888:42"
    assert channels.inbound_calls[0].answer == "blue"


async def test_cross_chat_tap_finds_no_option_record_and_does_not_resolve(
    http_recorder, fake_redis, channels, conversations
):
    # Chat 999 delivered an options message anchored on message_id 42 (its side record is
    # opts:123456:999:42). A tap arriving from chat 888 carrying the same message_id 42 looks up
    # opts:123456:888:42 — a MISS — so it bridges its own tapped label in chat 888 and never resolves
    # chat 999's ask.
    _seed_options(fake_redis, ["red", "blue"], message_id=42, chat_id=999)
    keyboard = [[_button("Red", "0"), _button("Blue", "1")]]
    response = await inbound(
        make_inbound_request(
            _callback_update(chat_id=888, message_id=42, data="1", keyboard=keyboard), headers=_VALID_HEADERS
        )
    )
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["client_address"] == "888"
    assert call["text"] == "Blue"
    # Chat 999's own side record is untouched.
    assert fake_redis.store["channel:telegram:opts:123456:999:42"]


# --- a reply with no update id ---


async def test_reply_without_update_id_is_rejected(http_recorder, fake_redis, channels):
    # update_id is the bridge's idempotency key: a reply lacking it is malformed (400), never resolved
    # or bridged without one.
    update = {
        "message": {
            "message_id": 1001,
            "chat": {"id": 777},
            "reply_to_message": {"message_id": 42},
            "text": "the blue one",
        }
    }
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 400
    assert _body(response) == {"error": "update carries no integer update_id"}
    assert channels.inbound_calls == []


# --- _resolve_callback defensive guards ---


async def test_resolve_callback_non_dict_query_is_ignored(http_recorder, fake_redis):
    # The defensive guard for a non-dict callback_query (the inbound() caller checks this,
    # so it is only reachable by a direct call): acked-ignored, never a raise.
    from tai42_channel_telegram.inbound import _resolve_callback

    response = await _resolve_callback(_BOT, {"callback_query": "not-a-dict"})
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}


async def test_callback_tap_without_anchor_message_id_is_ignored(http_recorder, fake_redis, channels):
    # A callback_query whose message carries no message_id has no anchor to key the option
    # record on: acked-ignored (the query is still answered so the spinner clears), never a
    # ladder call or a 5xx redelivery loop.
    update = {
        "update_id": 9,
        "callback_query": {"id": "cb-1", "message": {"chat": {"id": 777}}, "data": "0"},
    }
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert channels.inbound_calls == []
    assert len(_answered_callbacks(http_recorder)) == 1


def _media_update(
    chat_id: int = 777,
    update_id: int = 7,
    caption: str | None = None,
    reply_to_message_id: int | None = None,
    **members: Any,
) -> dict[str, Any]:
    """A message carrying one media member; a ``reply_to_message_id`` makes it a ForceReply reply."""
    message: dict[str, Any] = {"message_id": 1001, "chat": {"id": chat_id}, **members}
    if caption is not None:
        message["caption"] = caption
    if reply_to_message_id is not None:
        message["reply_to_message"] = {"message_id": reply_to_message_id}
    return {"update_id": update_id, "message": message}


# A well-formed served-media id: 43 urlsafe-base64 chars, matching the contract's route id.
_SERVED_ID = "A" * 43
# The bot token the test env injects (conftest ``channel_env``) — asserted absent from faults.
_BOT_TOKEN = "123456:test-token"


def _ingested(
    kind: MediaKind,
    *,
    media_id: str = _SERVED_ID,
    size: int = 900,
    sha256: str = "sha-hex",
    mime: str = "image/png",
    filename: str | None = None,
) -> IngestedMedia:
    """A served :class:`IngestedMedia` the media-seam stub returns for the happy path."""
    item = MediaItem(kind=kind, url=f"/api/interactions/media/{media_id}", filename=filename)
    return IngestedMedia(item=item, media_id=media_id, size=size, sha256=sha256, mime=mime)


def _fake_open_stream(
    *,
    chunks: tuple[bytes, ...] = (b"bytes",),
    content_type: str | None = None,
    content_length: int | None = None,
    raise_at_open: BaseException | None = None,
):
    """A stand-in for the kit's ``open_media_stream`` async context manager.

    Yields a ``MediaStream``-shaped object (``content_type``/``content_length``/``host``/
    ``chunks``); ``raise_at_open`` makes entering the context raise (a fetch-open fault)."""

    @asynccontextmanager
    async def _open(url: str, *, headers: Any = None, auth: Any = None, follow_redirects: bool = False):
        if raise_at_open is not None:
            raise raise_at_open

        async def _chunks():
            for chunk in chunks:
                yield chunk

        yield SimpleNamespace(
            content_type=content_type, content_length=content_length, host="file.telegram.test", chunks=_chunks()
        )

    return _open


def _getfile_responder(*, file_path: str = "photos/file_1.jpg", status: int = 200, ok: bool = True):
    """An http_recorder responder: ``getFile`` answers per ``status``/``ok``/``file_path``; every
    other call gets a generic ok:true result."""

    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getFile"):
            if status != 200:
                return httpx.Response(status, json={"ok": False, "error_code": status, "description": "nope"})
            if not ok:
                return httpx.Response(200, json={"ok": False, "error_code": 400, "description": "nope"})
            return httpx.Response(200, json={"ok": True, "result": {"file_path": file_path}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": 777}}})

    return responder


async def test_captioned_photo_fetches_ingests_and_bridges_served_attachment(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A captioned photo: getFile -> stream -> ingest_media -> a served attachment. The caption is
    # the turn text, media_id is the SERVED id (never the raw file_id), media_size is the actual
    # bytes read, and the typed MediaItem rides ``attachments``.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE, size=900, mime="image/png")
    update = _media_update(
        photo=[{"file_id": "small", "file_size": 100}, {"file_id": "big", "file_size": 900}],
        caption="look at this",
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "look at this"
    assert call["params"]["media_kind"] == "image"
    assert call["params"]["media_id"] == _SERVED_ID
    assert call["params"]["media_sha256"] == media.ingest_result.sha256  # the seam's digest of the served bytes
    assert call["params"]["media_size"] == "900"
    assert call["attachments"] == [media.ingest_result.item]
    # The largest photo size's file_id was the one fetched; the vendor gives photos no mime, so the
    # seam's declared_mime falls back to the stream's content type.
    ingest = media.ingest_calls[0]
    assert ingest.declared_mime == "image/png"
    assert ingest.kind_hint == "image"
    assert ingest.origin.channel_id == "telegram"
    assert ingest.origin.participant_identity == "777"
    assert ingest.origin.message_id == "123456:7"
    assert ingest.own.model_dump(exclude_none=True) == {}


async def test_a_file_is_ingested_under_the_bots_own_media_settings(
    http_recorder, fake_redis, media, connectors: StubConnectors, monkeypatch: pytest.MonkeyPatch
):
    own = {"max_image_bytes": 10, "image_mime_allowlist": ["image/png"]}
    connectors.connect(BOT_ID, _BOT_TOKEN, CONNECTION_ID, settings={"option_tap_ttl_seconds": 60, "media": own})
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE)
    await inbound(make_inbound_request(_media_update(photo=[{"file_id": "big"}]), headers=_VALID_HEADERS))
    assert media.ingest_calls[0].own == MediaIngestOwn.model_validate(own)


async def test_captionless_document_bridges_served_attachment_and_sanitised_placeholder(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A caption-less document: the "[document: <name>]" placeholder is the non-blank turn text and
    # the served id/mime/filename ride the parity params; media_id is the SERVED id.
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.pdf")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_result = _ingested(MediaKind.DOCUMENT, mime="application/pdf", filename="report.pdf")
    update = _media_update(
        document={"file_id": "doc1", "file_name": "report.pdf", "mime_type": "application/pdf", "file_size": 2048},
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "[document: report.pdf]"
    assert call["params"]["media_kind"] == "document"
    assert call["params"]["media_id"] == _SERVED_ID
    assert call["params"]["media_sha256"] == media.ingest_result.sha256  # the seam's digest of the served bytes
    assert call["params"]["media_filename"] == "report.pdf"
    assert call["params"]["media_mime_type"] == "application/pdf"
    assert call["attachments"] == [media.ingest_result.item]
    # The seam is handed the vendor-declared mime and the RAW filename to sanitise.
    assert media.ingest_calls[0].declared_mime == "application/pdf"
    assert media.ingest_calls[0].filename == "report.pdf"
    assert media.ingest_calls[0].declared_size == 2048


async def test_animation_with_document_member_bridges_as_animation_video(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # Telegram sends an animation as BOTH an animation and a document member; _MEDIA_SPECS orders
    # animation first, so the one bridged turn maps to the animation (generic video) kind and the
    # animation member's file_id is the one fetched, never the document member's.
    http_recorder.responder = _getfile_responder(file_path="animations/file_1.mp4")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="video/mp4"))
    media.ingest_result = _ingested(MediaKind.VIDEO, mime="video/mp4")
    update = _media_update(
        animation={"file_id": "anim1", "file_name": "clip.gif", "mime_type": "video/mp4", "file_size": 4096},
        document={"file_id": "doc1", "file_name": "clip.gif", "mime_type": "video/mp4", "file_size": 4096},
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["params"]["media_kind"] == "video"
    assert call["params"]["media_kind"] != "document"
    assert call["params"]["media_id"] == _SERVED_ID


async def test_voice_note_bridges_as_voice_audio(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A voice note maps to the generic audio kind with media_voice=true and the "[voice message]"
    # placeholder as its turn text; media_id is the served reference.
    http_recorder.responder = _getfile_responder(file_path="voice/file_1.ogg")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="audio/ogg"))
    media.ingest_result = _ingested(MediaKind.AUDIO, mime="audio/ogg")
    update = _media_update(voice={"file_id": "v1", "mime_type": "audio/ogg", "file_size": 512})
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "[voice message]"
    assert call["params"]["media_kind"] == "audio"
    assert call["params"]["media_voice"] == "true"
    assert call["params"]["media_id"] == _SERVED_ID
    assert media.ingest_calls[0].declared_mime == "audio/ogg"


async def test_animated_sticker_bridges_with_animated_flag(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # An animated sticker carries sticker_animated=true and media_kind "sticker"; the served
    # attachment resolves to an image/video item. Its turn text is the "[sticker]" placeholder.
    http_recorder.responder = _getfile_responder(file_path="stickers/file_1.webp")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/webp"))
    media.ingest_result = _ingested(MediaKind.IMAGE, mime="image/webp")
    update = _media_update(sticker={"file_id": "s1", "is_animated": True, "file_size": 64})
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "[sticker]"
    assert call["params"]["media_kind"] == "sticker"
    assert call["params"]["sticker_animated"] == "true"
    assert call["params"]["media_id"] == _SERVED_ID


async def test_media_bridge_dedupe_key_is_the_update_id(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # The bridged media turn's provider_message_id and the ingest origin.message_id are BOTH the
    # bot's update id — the idempotency key a Telegram redelivery is deduped by.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], update_id=4242)
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert conversations.accept_calls[0]["provider_message_id"] == "123456:4242"
    assert conversations.accept_calls[0]["medium_message_id"] == "1001"
    assert media.ingest_calls[0].origin.message_id == "123456:4242"


async def test_getfile_permanent_failure_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A getFile error response for an unknown/expired file is PERMANENT: notify COULD_NOT_RECEIVE
    # and ack (no caption -> notice + ack only), never a raise/redelivery and never a bridged turn.
    http_recorder.responder = _getfile_responder(status=404)
    update = _media_update(photo=[{"file_id": "gone", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert len(conversations.rejected_calls) == 1
    rejected = conversations.rejected_calls[0]
    assert rejected["kind"] == "image"
    assert rejected["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_a_redelivered_rejected_media_sends_no_second_notice(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # The caption's bridge fails transiently after the notice went out, so the update raises and
    # Telegram redelivers it: the redelivery bridges the caption but repeats no notice.
    http_recorder.responder = _getfile_responder(status=404)
    update = _media_update(photo=[{"file_id": "gone", "file_size": 900}], caption="the blue one", update_id=4242)
    conversations.accept_error = RuntimeError("redis down")
    with pytest.raises(RuntimeError, match="redis down"):
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    conversations.accept_error = None

    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    (rejected,) = conversations.rejected_calls
    assert rejected["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE
    assert [call["text"] for call in conversations.accept_calls] == ["the blue one", "the blue one"]


async def test_getfile_transient_5xx_raises_for_redelivery(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A getFile 5xx is TRANSIENT: the handler raises (-> 500) so Telegram redelivers; no turn, no
    # rejection notice, no dedupe record.
    http_recorder.responder = _getfile_responder(status=503)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    with pytest.raises(ChannelDeliveryError):
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert conversations.accept_calls == []
    assert conversations.rejected_calls == []


async def test_getfile_429_raises_for_redelivery(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A getFile 429 (Too Many Requests — a vendor throttle) is TRANSIENT: the handler raises
    # (-> 500) so Telegram redelivers; the update is neither acked nor deduped, no turn, no notice.
    http_recorder.responder = _getfile_responder(status=429)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    with pytest.raises(ChannelDeliveryError):
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert conversations.accept_calls == []
    assert conversations.rejected_calls == []


async def test_getfile_ok_false_body_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A 200 getFile body carrying ok:false (an unknown/expired file) is a PERMANENT
    # TelegramRefusedError: the door notifies COULD_NOT_RECEIVE and acks, never a raise.
    http_recorder.responder = _getfile_responder(ok=False)
    update = _media_update(photo=[{"file_id": "gone", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert len(conversations.rejected_calls) == 1
    assert conversations.rejected_calls[0]["kind"] == "image"
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_getfile_missing_file_path_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A 200 getFile body that is ok:true but carries no file_path leaves nothing to fetch: a PERMANENT
    # TelegramRefusedError -> the door notifies COULD_NOT_RECEIVE and acks, never a raise.
    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42, "chat": {"id": 777}}})

    http_recorder.responder = responder
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert len(conversations.rejected_calls) == 1
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_over_cap_media_rejects_too_large(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # The ingest seam raising MediaTooLargeError is a PERMANENT reject mapped to TOO_LARGE + ack.
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.pdf")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_error = MediaTooLargeError("declared media size exceeds the cap")
    update = _media_update(
        document={"file_id": "doc1", "file_name": "big.pdf", "mime_type": "application/pdf", "file_size": 15_000_000},
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert conversations.rejected_calls[0]["kind"] == "document"
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.TOO_LARGE


async def test_disallowed_media_type_rejects_unsupported_type_and_bridges_caption(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # The ingest seam raising MediaTypeNotAllowedError is a PERMANENT reject mapped to
    # UNSUPPORTED_TYPE; a caption present ALSO bridges as a text-only turn (the served media does not
    # exist, so no media_id/sha/size/filename — only the kind and the vendor-declared mime).
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.svg")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_error = MediaTypeNotAllowedError("svg is active content")
    update = _media_update(
        document={"file_id": "doc1", "file_name": "x.svg", "mime_type": "image/svg+xml", "file_size": 2048},
        caption="have a look",
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}  # the caption turn bridged
    assert conversations.rejected_calls[0]["kind"] == "document"
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "have a look"
    assert call["medium_message_id"] == "1001"
    assert call["attachments"] is None
    assert "media_id" not in call["params"]
    assert call["params"]["media_kind"] == "document"
    assert call["params"]["media_mime_type"] == "image/svg+xml"


async def test_media_store_unavailable_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # The ingest seam raising MediaStoreUnavailableError (no blob provider configured) is a PERMANENT
    # reject mapped to COULD_NOT_RECEIVE; no caption -> notice + ack only, never a raise/redelivery.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_error = MediaStoreUnavailableError("no blob provider")
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert conversations.rejected_calls[0]["kind"] == "image"
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_two_overlapping_deliveries_of_one_rejected_media_send_one_notice(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # Telegram may redeliver an update while the first delivery is still sending its notice: the
    # notice is claimed before it is sent, so the overlapping copy sends nothing.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_error = MediaStoreUnavailableError("no blob provider")
    gate = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def slow_notice(**kwargs: Any) -> None:
        sent.append(kwargs)
        await gate.wait()

    monkeypatch.setattr(conversations, "notify_inbound_rejected", slow_notice)

    async def open_gate() -> None:
        for _ in range(50):
            await asyncio.sleep(0)
        gate.set()

    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    await asyncio.gather(
        inbound(make_inbound_request(update, headers=_VALID_HEADERS)),
        inbound(make_inbound_request(update, headers=_VALID_HEADERS)),
        open_gate(),
    )

    assert len(sent) == 1


async def test_url_guard_reject_at_open_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # An SSRF UrlGuardError raised while opening the file stream is a PERMANENT reject mapped to
    # COULD_NOT_RECEIVE + ack, never a raise/redelivery.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(
        inbound_media_module,
        "open_media_stream",
        _fake_open_stream(raise_at_open=UrlGuardError("SSRF guard: blocked host")),
    )
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_torn_body_read_raises_for_redelivery(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A body-read fault surfaced by the seam as MediaSourceReadError is TRANSIENT: it raises so
    # Telegram redelivers, never a permanent reject.
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_error = MediaSourceReadError("media source read failed: ReadError")
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    with pytest.raises(MediaSourceReadError):
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert conversations.rejected_calls == []


async def test_stream_open_transient_fetch_fault_raises(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A connect/timeout/5xx at stream open is a transient MediaFetchError (.transient True): raise
    # for redelivery, never a permanent reject.
    http_recorder.responder = _getfile_responder()
    fault = MediaFetchError(host="file.telegram.test", cause_class="ConnectTimeout")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(raise_at_open=fault))
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    with pytest.raises(MediaFetchError):
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert conversations.rejected_calls == []


async def test_stream_open_permanent_fetch_fault_rejects_could_not_receive(
    http_recorder, fake_redis, conversations, monkeypatch: pytest.MonkeyPatch
):
    # A 4xx at stream open is a non-transient MediaFetchError (.transient False): a permanent
    # COULD_NOT_RECEIVE reject + ack, never a raise.
    http_recorder.responder = _getfile_responder()
    fault = MediaFetchError(host="file.telegram.test", status_code=403)
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(raise_at_open=fault))
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.COULD_NOT_RECEIVE


async def test_fetch_fault_never_leaks_the_bot_token(http_recorder, fake_redis, monkeypatch: pytest.MonkeyPatch):
    # The file URL carries the bot token in its PATH. A fetch fault's message and its whole
    # __cause__/__context__ chain must never contain the token (the kit's faults are URL-free).
    http_recorder.responder = _getfile_responder()
    fault = MediaFetchError(host="file.telegram.test", cause_class="ReadError")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(raise_at_open=fault))
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}])
    with pytest.raises(MediaFetchError) as excinfo:
        await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    exc: BaseException | None = excinfo.value
    seen: list[BaseException] = []
    while exc is not None and exc not in seen:
        seen.append(exc)
        assert _BOT_TOKEN not in str(exc)
        exc = exc.__cause__ or exc.__context__


async def test_rejected_media_with_caption_also_bridges_the_caption(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A permanent reject with a caption present: the participant is notified AND a text-only turn
    # carrying the caption is bridged (the served media does not exist, so no media_id/sha/size/
    # filename and never the raw vendor filename — only the kind and the vendor-declared mime).
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.pdf")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_error = MediaTooLargeError("over cap")
    update = _media_update(
        document={"file_id": "doc1", "file_name": "big.pdf", "mime_type": "application/pdf", "file_size": 15_000_000},
        caption="please review",
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.TOO_LARGE
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "please review"
    assert call["attachments"] is None
    assert "media_id" not in call["params"]
    assert "media_filename" not in call["params"]
    assert call["params"]["media_kind"] == "document"
    assert call["params"]["media_mime_type"] == "application/pdf"


async def test_media_reply_to_pending_ask_resolves_the_ask_with_ingested_params(
    http_recorder, fake_redis, conversations, channels, media, monkeypatch: pytest.MonkeyPatch
):
    # A photo REPLYING to a pending ForceReply question resolves that ask exactly as a text reply
    # does: the answer text is the caption and the parity media_* params ride the ask (with the
    # SERVED media_id and the seam's sha256 — the answer ladder carries no typed attachment), so the
    # ask is resolved via the ladder and no fresh-turn bridge is made.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE, size=900, mime="image/png")
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], caption="the blue one", reply_to_message_id=42)
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "forwarded"}}
    assert len(media.ingest_calls) == 1  # the bytes are ingested FIRST, before the resolve/bridge split
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.correlation_key == "123456:777:42"  # the replied-to anchor scoped by the bot and its chat
    assert call.answer == "the blue one"  # the caption is the answer text
    assert call.bridge.params["media_kind"] == "image"
    assert call.bridge.params["media_id"] == _SERVED_ID  # the SERVED id, never the raw file_id
    assert call.bridge.params["media_sha256"] == media.ingest_result.sha256
    assert conversations.accept_calls == []  # a resolved ask never bridges an accept turn


async def test_media_reply_to_unknown_message_bridges_as_a_turn(
    http_recorder, fake_redis, conversations, channels, media, monkeypatch: pytest.MonkeyPatch
):
    # A photo replying to a message that is NOT a pending ask: the ladder returns NO_CORRELATION and
    # the media turn bridges as a fresh turn, carrying the typed attachment and the parity params.
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], caption="look", reply_to_message_id=99)
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(channels.inbound_calls) == 1  # the ladder was consulted first
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "look"
    assert call["attachments"] == [media.ingest_result.item]  # the typed attachment rides the bridge alone
    assert call["params"]["media_id"] == _SERVED_ID


async def test_rejected_media_reply_leaves_the_ask_pending(
    http_recorder, fake_redis, conversations, channels, media, monkeypatch: pytest.MonkeyPatch
):
    # An over-cap photo REPLYING to a pending ask never resolves it: the participant is told the
    # media could not be received (TOO_LARGE) and the ask stays pending (the ladder is never
    # consulted); a caption present is still bridged as a text-only turn so the words are not lost.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED  # would resolve if ever consulted
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_error = MediaTooLargeError("over cap")
    update = _media_update(
        photo=[{"file_id": "big", "file_size": 15_000_000}], caption="please review", reply_to_message_id=42
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "accepted"}}  # the caption turn bridged
    assert channels.inbound_calls == []  # the ask was never resolved
    assert conversations.rejected_calls[0]["reason"] is InboundRejectionReason.TOO_LARGE
    assert len(conversations.accept_calls) == 1
    call = conversations.accept_calls[0]
    assert call["text"] == "please review"
    assert call["attachments"] is None
    assert "media_id" not in call["params"]


async def test_telegram_parity_media_filename_equals_sanitised(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # A document whose vendor file_name carries a control char and a bidi override: the parity
    # media_filename is the seam's SANITISED name, and the raw vendor name is in NO param value.
    raw_name = "re‮port\x00.pdf"
    sanitised = "report.pdf"
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.pdf")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_result = _ingested(MediaKind.DOCUMENT, mime="application/pdf", filename=sanitised)
    update = _media_update(
        document={"file_id": "doc1", "file_name": raw_name, "mime_type": "application/pdf", "file_size": 2048},
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    call = conversations.accept_calls[0]
    assert call["params"]["media_filename"] == sanitised
    assert all(raw_name not in value and "‮" not in value for value in call["params"].values())
    # The seam receives the RAW vendor filename to sanitise; the raw name never leaves via params.
    assert media.ingest_calls[0].filename == raw_name


async def test_telegram_placeholder_label_uses_sanitised_filename(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch
):
    # The same document with no caption: the bridged turn text is "[document: <sanitised>]" and
    # the raw vendor file_name appears nowhere in the turn text or params.
    raw_name = "re‮port\x00.pdf"
    sanitised = "report.pdf"
    http_recorder.responder = _getfile_responder(file_path="documents/file_1.pdf")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_result = _ingested(MediaKind.DOCUMENT, mime="application/pdf", filename=sanitised)
    update = _media_update(
        document={"file_id": "doc1", "file_name": raw_name, "mime_type": "application/pdf", "file_size": 2048},
    )
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    call = conversations.accept_calls[0]
    assert call["text"] == f"[document: {sanitised}]"
    assert raw_name not in call["text"]
    assert all(raw_name not in value for value in call["params"].values())


async def test_unmappable_content_notifies_rejection_and_makes_no_turn(http_recorder, fake_redis, conversations):
    # A poll is content Telegram sends that this channel cannot map to a turn: the door routes it
    # to the shared notify_inbound_rejected chokepoint (one generic notice + operator event) and
    # acks it, never a silent drop and never a bridged turn.
    update = _media_update(poll={"id": "p1", "question": "which?"})
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.accept_calls == []
    assert len(conversations.rejected_calls) == 1
    rejected = conversations.rejected_calls[0]
    assert rejected["channel_id"] == "telegram"
    assert rejected["recipient"] == "777"
    assert rejected["sender_identity"] == "123456"
    assert rejected["kind"] == "poll"
    assert rejected["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(_media_update(poll={"id": "p1", "question": "which?"}), id="unsupported-content"),
        pytest.param(_media_update(photo=[{"file_id": "gone", "file_size": 900}]), id="unreceived-media"),
        pytest.param(_callback_update(), id="unreadable-tap"),
    ],
)
@pytest.mark.parametrize(("sender", "locale"), [({"language_code": "pt-br"}, "pt-BR"), ({}, None)])
async def test_a_refusal_carries_the_senders_language(
    http_recorder, fake_redis, conversations, update: dict[str, Any], sender: dict[str, str], locale: str | None
):
    http_recorder.responder = _getfile_responder(status=404)
    (content,) = (key for key in update if key != "update_id")
    sent = {**update, content: {**update[content], "from": sender}}
    response = await inbound(make_inbound_request(sent, headers=_VALID_HEADERS))
    assert response.status_code == 200
    (rejected,) = conversations.rejected_calls
    assert rejected["locale"] == locale


def test_each_content_member_without_a_reader_emits_a_neutral_kind():
    # The vendor member names are matched only inside the channel; what leaves it as the
    # rejection kind is the channel's own neutral content label.
    assert set(_CONTENT_LABELS.values()) == {
        "poll",
        "dice",
        "venue",
        "contact",
        "location",
        "game",
        "story",
        "paid_media",
        "checklist",
        "giveaway",
        "giveaway_winners",
        "rich_message",
    }


@pytest.mark.parametrize(("member", "kind"), sorted(_CONTENT_LABELS.items()))
async def test_user_sent_content_without_a_reader_notifies_rejection(
    member, kind, http_recorder, fake_redis, conversations
):
    # Each content member a user can send (or forward) that this channel has no reader for gets
    # the one generic notice naming its neutral kind, never a silent ack.
    content: dict[str, Any] = {member: {}}
    update = _media_update(**content)
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert conversations.accept_calls == []
    (rejected,) = conversations.rejected_calls
    assert rejected["kind"] == kind
    assert rejected["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE


async def test_a_message_with_no_content_member_is_rejected_as_other(http_recorder, fake_redis, conversations):
    # The Bot API delivers a content type it does not model as a message with no content member.
    response = await inbound(make_inbound_request(_media_update(), headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert conversations.accept_calls == []
    (rejected,) = conversations.rejected_calls
    assert rejected["kind"] == "other"
    assert rejected["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE


@pytest.mark.parametrize("member", sorted(_SERVICE_MEMBERS))
async def test_a_service_message_stays_ignored(member, http_recorder, fake_redis, conversations):
    members: dict[str, Any] = {member: {}}
    update = _media_update(**members)
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert conversations.rejected_calls == []
    assert conversations.accept_calls == []


# ``Message`` members of the Bot API page that the channel's member sets place, in page order.
_PAGE_MESSAGE_MEMBERS = (
    "message_id",
    "message_thread_id",
    "direct_messages_topic",
    "from",
    "sender_chat",
    "sender_boost_count",
    "sender_business_bot",
    "sender_tag",
    "receiver_user",
    "ephemeral_message_id",
    "date",
    "business_connection_id",
    "chat",
    "forward_origin",
    "is_topic_message",
    "is_automatic_forward",
    "reply_to_message",
    "external_reply",
    "quote",
    "reply_to_story",
    "reply_to_checklist_task_id",
    "reply_to_poll_option_id",
    "via_bot",
    "edit_date",
    "has_protected_content",
    "is_from_offline",
    "is_paid_post",
    "media_group_id",
    "author_signature",
    "paid_star_count",
    "text",
    "entities",
    "link_preview_options",
    "suggested_post_info",
    "effect_id",
    "rich_message",
    "animation",
    "audio",
    "document",
    "live_photo",
    "paid_media",
    "photo",
    "sticker",
    "story",
    "video",
    "video_note",
    "voice",
    "widget",
    "caption",
    "caption_entities",
    "show_caption_above_media",
    "has_media_spoiler",
    "checklist",
    "contact",
    "dice",
    "game",
    "poll",
    "venue",
    "location",
    "new_chat_members",
    "left_chat_member",
    "chat_owner_left",
    "chat_owner_changed",
    "new_chat_title",
    "new_chat_photo",
    "delete_chat_photo",
    "group_chat_created",
    "supergroup_chat_created",
    "channel_chat_created",
    "message_auto_delete_timer_changed",
    "migrate_to_chat_id",
    "migrate_from_chat_id",
    "pinned_message",
    "users_shared",
    "chat_shared",
    "gift",
    "unique_gift",
    "gift_upgrade_sent",
    "connected_website",
    "write_access_allowed",
    "passport_data",
    "proximity_alert_triggered",
    "boost_added",
    "chat_background_set",
    "checklist_tasks_done",
    "checklist_tasks_added",
    "community_chat_added",
    "community_chat_joined",
    "community_chat_removed",
    "direct_message_price_changed",
    "forum_topic_created",
    "forum_topic_edited",
    "forum_topic_closed",
    "forum_topic_reopened",
    "general_forum_topic_hidden",
    "general_forum_topic_unhidden",
    "giveaway_created",
    "giveaway",
    "giveaway_winners",
    "giveaway_completed",
    "managed_bot_created",
    "paid_message_price_changed",
    "paid_messages_waived",
    "poll_option_added",
    "poll_option_deleted",
    "suggested_post_approved",
    "suggested_post_approval_failed",
    "suggested_post_declined",
    "suggested_post_paid",
    "ton_wallet_transfer",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "web_app_data",
    "reply_markup",
)

# Members that describe a message rather than carry its content.
_ATTRIBUTE_MEMBERS = frozenset(
    {
        "message_id",
        "message_thread_id",
        "direct_messages_topic",
        "from",
        "sender_chat",
        "sender_boost_count",
        "sender_business_bot",
        "sender_tag",
        "receiver_user",
        "ephemeral_message_id",
        "date",
        "business_connection_id",
        "chat",
        "forward_origin",
        "is_topic_message",
        "is_automatic_forward",
        "reply_to_message",
        "external_reply",
        "quote",
        "reply_to_story",
        "reply_to_checklist_task_id",
        "reply_to_poll_option_id",
        "via_bot",
        "edit_date",
        "has_protected_content",
        "is_from_offline",
        "is_paid_post",
        "media_group_id",
        "author_signature",
        "paid_star_count",
        "entities",
        "link_preview_options",
        "suggested_post_info",
        "effect_id",
        "caption",
        "caption_entities",
        "show_caption_above_media",
        "has_media_spoiler",
        "reply_markup",
    }
)

# Members the channel reads: the text and the media members.
_READER_MEMBERS = frozenset({"text", "photo"} | {spec.member for spec in inbound_media_module._MEDIA_SPECS})

# User content no reader or label names: the classifier sends it to the ``other`` default.
_DEFAULT_CONTENT_MEMBERS = frozenset({"live_photo", "widget", "passport_data"})


def test_every_message_member_of_the_cited_page_is_classified():
    """Each ``Message`` member of the page is a reader member, a label, a service member, an
    attribute, or user content that falls to the ``other`` default — exactly one of them.

    Members the classifier sends to the default are not all listed. A member added to
    ``_PAGE_MESSAGE_MEMBERS`` is red here until it is placed in one group.
    """
    groups = (_READER_MEMBERS, set(_CONTENT_LABELS), _SERVICE_MEMBERS, _ATTRIBUTE_MEMBERS, _DEFAULT_CONTENT_MEMBERS)
    for member in _PAGE_MESSAGE_MEMBERS:
        assert sum(member in group for group in groups) == 1, member
    page = set(_PAGE_MESSAGE_MEMBERS)
    assert set(_CONTENT_LABELS) <= page
    assert page >= _SERVICE_MEMBERS
    assert page >= _READER_MEMBERS


@pytest.mark.parametrize("member", [*sorted(_DEFAULT_CONTENT_MEMBERS), "some_future_member"])
async def test_a_content_member_without_a_label_is_rejected_as_other(
    member, http_recorder, fake_redis, conversations, caplog
):
    # A member no reader, label or service entry names is user content this channel cannot read:
    # one generic notice of kind ``other``, and a WARNING naming the members the message carried.
    members: dict[str, Any] = {member: {}}
    update = _media_update(**members)
    with caplog.at_level("WARNING"):
        response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))
    assert response.status_code == 200
    assert conversations.accept_calls == []
    (rejected,) = conversations.rejected_calls
    assert rejected["kind"] == "other"
    assert rejected["reason"] is InboundRejectionReason.UNSUPPORTED_TYPE
    assert any(record.levelname == "WARNING" and member in record.getMessage() for record in caplog.records)


def _dropped(unit: str) -> float:
    from prometheus_client import REGISTRY

    return (
        REGISTRY.get_sample_value("tai_entry_params_dropped_total", {"door": "channel:telegram", "unit": unit}) or 0.0
    )


async def test_an_over_cap_reply_param_value_is_dropped_with_a_warning_and_counted(
    http_recorder, fake_redis, channels, conversations, caplog
):
    # An authored description over the per-value cap is DROPPED (never truncated): one WARNING
    # names the door and the key (never the value), the drop is counted, and the id still rides.
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    long_description = "d" * 600
    _seed_option_records(
        fake_redis,
        [{"callback_data": "yes-1", "text": "Yes", "id": "yes-1", "description": long_description}],
    )
    before = _dropped("value")
    with caplog.at_level("WARNING"):
        await inbound(make_inbound_request(_callback_update(data="yes-1"), headers=_VALID_HEADERS))

    assert conversations.accept_calls[0]["params"] == {"reply_id": "yes-1"}
    assert _dropped("value") == before + 1
    drops = [r for r in caplog.records if r.levelname == "WARNING" and "reply_description" in r.getMessage()]
    assert len(drops) == 1
    assert "channel:telegram" in drops[0].getMessage()
    assert long_description not in drops[0].getMessage()


async def test_an_over_bound_params_set_bridges_without_params_and_is_counted(fake_redis, conversations, caplog):
    # Telegram redelivers a 5xx forever: an over-bound set is DROPPED and the turn proceeds.
    from tai42_channel_telegram.inbound_bridge import _bridge

    before = _dropped("set")
    over_bound = {f"k{i}": "v" for i in range(17)}
    with caplog.at_level("WARNING"):
        await _bridge(
            _BOT,
            777,
            "hello",
            {"update_id": 9001},
            medium_message_id="1",
            reply_to_medium_message_id=None,
            params=over_bound,
        )

    (call,) = conversations.accept_calls
    assert call["params"] is None
    assert call["text"] == "hello"
    assert _dropped("set") == before + 1
    assert [r for r in caplog.records if "channel:telegram entry params dropped" in r.getMessage()]


# --- the quoted message's id ------------------------------------------------------------------


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED])
async def test_a_reply_hands_the_ladder_bridge_the_replied_message_id(http_recorder, fake_redis, channels, outcome):
    channels.inbound_outcome = outcome
    await inbound(make_inbound_request(_reply_update(replied_message_id=7), headers=_VALID_HEADERS))

    (call,) = channels.inbound_calls
    assert call.bridge.reply_to_medium_message_id == "7"


async def test_a_reply_whose_ask_is_gone_bridges_with_the_replied_message_id(
    http_recorder, fake_redis, conversations, channels
):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    await inbound(make_inbound_request(_reply_update(replied_message_id=7), headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] == "7"


async def test_a_message_replying_to_nothing_bridges_with_no_replied_message_id(
    http_recorder, fake_redis, conversations
):
    await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] is None


def _topic_update(*, thread_id: int, replied_message_id: int) -> dict[str, Any]:
    """A message posted in forum topic ``thread_id`` whose ``reply_to_message`` is ``replied_message_id``."""
    update = _text_update()
    update["message"]["is_topic_message"] = True
    update["message"]["message_thread_id"] = thread_id
    update["message"]["reply_to_message"] = {"message_id": replied_message_id}
    return update


async def test_a_topic_message_whose_reply_is_the_topic_start_replies_to_nothing(
    http_recorder, fake_redis, conversations, channels
):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    await inbound(make_inbound_request(_topic_update(thread_id=50, replied_message_id=50), headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] is None


async def test_a_reply_inside_a_topic_names_the_replied_message(http_recorder, fake_redis, conversations, channels):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    await inbound(make_inbound_request(_topic_update(thread_id=50, replied_message_id=61), headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] == "61"


async def test_an_external_reply_only_replies_to_nothing(http_recorder, fake_redis, conversations):
    # ``external_reply`` names a message of another chat: its id is not this chat's.
    update = _text_update()
    update["message"]["external_reply"] = {"origin": {"type": "user"}, "message_id": 7}
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] is None


@pytest.mark.parametrize("replied_message_id", ["7", True, None])
async def test_a_reply_without_an_integer_replied_id_replies_to_nothing(
    http_recorder, fake_redis, conversations, replied_message_id
):
    update = _text_update()
    update["message"]["reply_to_message"] = {"message_id": replied_message_id}
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] is None


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED])
async def test_a_keyboard_tap_hands_the_ladder_bridge_the_keyboard_message_id(
    http_recorder, fake_redis, channels, outcome
):
    channels.inbound_outcome = outcome
    _seed_options(fake_redis, ["red", "blue"], message_id=9)
    await inbound(make_inbound_request(_callback_update(message_id=9, data="1"), headers=_VALID_HEADERS))

    (call,) = channels.inbound_calls
    assert call.bridge.reply_to_medium_message_id == "9"


async def test_a_keyboard_tap_bridged_on_a_miss_carries_the_keyboard_message_id(
    http_recorder, fake_redis, channels, conversations
):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    _seed_options(fake_redis, ["red", "blue"], message_id=9)
    await inbound(make_inbound_request(_callback_update(message_id=9, data="1"), headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] == "9"


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED])
async def test_a_media_reply_answering_an_ask_hands_the_ladder_bridge_the_replied_message_id(
    http_recorder, fake_redis, channels, media, monkeypatch: pytest.MonkeyPatch, outcome
):
    channels.inbound_outcome = outcome
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], caption="this", reply_to_message_id=42)
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    (call,) = channels.inbound_calls
    assert call.bridge.reply_to_medium_message_id == "42"


async def test_a_media_reply_to_an_unknown_message_bridges_with_the_replied_message_id(
    http_recorder, fake_redis, conversations, channels, media, monkeypatch: pytest.MonkeyPatch
):
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream(content_type="image/png"))
    media.ingest_result = _ingested(MediaKind.IMAGE)
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], caption="look", reply_to_message_id=99)
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    (call,) = conversations.accept_calls
    assert call["reply_to_medium_message_id"] == "99"


@pytest.mark.parametrize("fault", ["getfile", "ingest"])
async def test_a_refused_media_reply_bridges_its_caption_with_the_replied_message_id(
    http_recorder, fake_redis, conversations, channels, media, monkeypatch: pytest.MonkeyPatch, fault
):
    # Both refusals (a permanent getFile failure and a refused ingest) bridge the caption quoting the same message.
    if fault == "getfile":
        http_recorder.responder = _getfile_responder(ok=False)
    else:
        http_recorder.responder = _getfile_responder()
        media.ingest_error = MediaTooLargeError("over cap")
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    update = _media_update(photo=[{"file_id": "big", "file_size": 900}], caption="please", reply_to_message_id=42)
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["text"] == "please"
    assert call["reply_to_medium_message_id"] == "42"


# --- the bot the path names ---------------------------------------------------------------------


def _delivery_keys(fake_redis: Any) -> list[str]:
    return [key for key in fake_redis.store if ":seen:" in key]


@pytest.mark.parametrize("refused", [False, True], ids=["no-connection", "refused-connection"])
async def test_an_update_of_a_bot_no_connection_serves_is_acked_and_writes_nothing(
    http_recorder, fake_redis, conversations, channels, connectors: StubConnectors, caplog, refused: bool
):
    if refused:
        connectors.connect("654321", "654321:test-token", "c2")
        connectors.refusals["c2"] = "the connection is in error"
    with caplog.at_level("INFO"):
        response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS, bot_id="654321"))

    assert response.status_code == 200
    assert _body(response) == {"data": {"status": "ignored"}}
    assert fake_redis.store == {}
    assert http_recorder.requests == []
    assert channels.inbound_calls == []
    assert conversations.accept_calls == []
    assert any("654321" in record.getMessage() for record in caplog.records)


async def test_a_wrong_secret_reads_no_connection(http_recorder, fake_redis, connectors: StubConnectors):
    response = await inbound(make_inbound_request(_text_update()))
    assert response.status_code == 401
    assert connectors.reads == []


async def test_one_update_id_at_two_bots_is_two_deliveries(
    http_recorder, fake_redis, conversations, connectors: StubConnectors
):
    connectors.connect("654321", "654321:test-token", "c2")
    for bot_id in (BOT_ID, "654321"):
        response = await inbound(make_inbound_request(_text_update(), headers=_VALID_HEADERS, bot_id=bot_id))
        assert _body(response) == {"data": {"status": "accepted"}}

    assert [(call["our_identity"], call["provider_message_id"]) for call in conversations.accept_calls] == [
        ("123456", "123456:7"),
        ("654321", "654321:7"),
    ]
    assert _delivery_keys(fake_redis) == ["channel:telegram:123456:seen:7", "channel:telegram:654321:seen:7"]


async def test_a_tap_at_one_bot_never_reads_the_options_of_another(
    http_recorder, fake_redis, conversations, channels, connectors: StubConnectors
):
    # One person's chats with two bots share the chat id, and their message numbers repeat.
    connectors.connect("654321", "654321:test-token", "c2")
    _seed_options(fake_redis, ["red", "blue"])
    update = _callback_update(data="1", keyboard=[[_button("Large", "1")]])
    await inbound(make_inbound_request(update, headers=_VALID_HEADERS, bot_id="654321"))

    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["text"] == "Large"
    (answered,) = _answered_callbacks(http_recorder)
    assert "/bot654321:test-token/" in str(answered.url)


# --- the asked chat answers, on the recipient list or not ---------------------------------------


async def test_a_reply_from_a_chat_off_the_recipient_list_answers_its_question(
    http_recorder, fake_redis, conversations, channels
):
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await inbound(make_inbound_request(_reply_update(chat_id=555), headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "forwarded"}}
    (call,) = channels.inbound_calls
    assert call.correlation_key == "123456:555:42"
    assert call.answer == "the blue one"
    assert conversations.accept_calls == []


async def test_a_tap_from_a_chat_off_the_recipient_list_answers_its_question(
    http_recorder, fake_redis, conversations, channels
):
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    _seed_options(fake_redis, ["red", "blue"], chat_id=555)
    response = await inbound(make_inbound_request(_callback_update(chat_id=555, data="1"), headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "forwarded"}}
    (call,) = channels.inbound_calls
    assert call.correlation_key == "123456:555:42"
    assert call.answer == "blue"
    assert conversations.accept_calls == []


# --- a question that ended at another door ------------------------------------------------------


async def _settled_question(fake_redis: Any) -> None:
    """A question with two options, sent as message 42 of chat 777, then ended at another door."""
    anchor = scoped_correlation_key(BOT_ID, "777", "42")
    deadline = datetime.now(UTC) + timedelta(seconds=600)
    correlation = Correlation(callback_url=_CALLBACK, interaction_id="int-1", ttl_deadline=deadline)
    await telegram_correlation_store.reserve(anchor, correlation)
    _seed_options(fake_redis, ["red", "blue"])
    await keep_ask_anchor("int-1", anchor, ttl_seconds=600)
    await release_ask("int-1")


async def test_a_tap_after_the_settlement_is_the_persons_message(http_recorder, fake_redis, conversations, channels):
    await _settled_question(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED  # would answer if ever consulted
    update = _callback_update(data="1", keyboard=[[_button("Red", "0"), _button("Blue", "1")]])
    response = await inbound(make_inbound_request(update, headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "accepted"}}
    assert channels.inbound_calls == []
    (call,) = conversations.accept_calls
    assert call["text"] == "Blue"
    assert call["reply_to_medium_message_id"] == "42"


async def test_a_reply_to_a_question_answered_elsewhere_enters_the_conversation(
    http_recorder, fake_redis, conversations, channels
):
    await _settled_question(fake_redis)
    response = await inbound(make_inbound_request(_reply_update(), headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "accepted"}}
    (asked,) = channels.inbound_calls
    assert await asked.store.get_correlation(asked.correlation_key) is None
    (call,) = conversations.accept_calls
    assert call["text"] == "the blue one"


# --- the bot download bound ---------------------------------------------------------------------


async def test_a_file_over_the_download_bound_is_too_large_and_never_asked_for(
    http_recorder, fake_redis, conversations, media
):
    document = {"file_id": "doc1", "mime_type": "application/pdf", "file_size": 20 * 1024 * 1024 + 1}
    response = await inbound(make_inbound_request(_media_update(document=document), headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "ignored"}}
    (rejected,) = conversations.rejected_calls
    assert rejected["reason"] is InboundRejectionReason.TOO_LARGE
    assert rejected["sender_identity"] == "123456"
    assert http_recorder.requests == []
    assert media.ingest_calls == []
    assert _delivery_keys(fake_redis) == ["channel:telegram:123456:seen:7", "channel:telegram:123456:seen:7:rejected"]


@pytest.mark.parametrize("size", [20 * 1024 * 1024, None], ids=["at-the-bound", "undeclared"])
async def test_a_file_within_the_download_bound_or_of_no_declared_size_is_fetched(
    http_recorder, fake_redis, conversations, media, monkeypatch: pytest.MonkeyPatch, size: int | None
):
    http_recorder.responder = _getfile_responder()
    monkeypatch.setattr(inbound_media_module, "open_media_stream", _fake_open_stream())
    media.ingest_result = _ingested(MediaKind.DOCUMENT, mime="application/pdf")
    document = {"file_id": "doc1", "mime_type": "application/pdf", "file_size": size}
    response = await inbound(make_inbound_request(_media_update(document=document), headers=_VALID_HEADERS))

    assert _body(response) == {"data": {"status": "accepted"}}
    assert len(media.ingest_calls) == 1
