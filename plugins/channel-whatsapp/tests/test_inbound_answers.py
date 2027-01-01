"""The correlated-answer ladder outcomes and the faithful bridge-text rendering
of a correlated reply (text / select tap / completed form)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tai42_contract.channels import AnswerForwardError, Correlation, InboundAnswerOutcome

import tai42_channel_whatsapp.inbound  # noqa: F401  (route registration side-effect)
from tai42_channel_whatsapp.correlation import PendingQuestion
from tai42_channel_whatsapp.inbound.answers import _render_answer_for_bridge

from .conftest import (
    _CALLBACK,
    _SEEN_KEY,
    _WAMID,
    PHONE_NUMBER_ID,
    WA_ID,
    FakeHttpx,
    FakeRedis,
    _pending_intact,
    _seed_pending,
    _seed_pending_form,
    _seed_pending_select,
    ask_token,
    form_reply_payload,
    interactive_payload,
    message_payload,
    signed_request,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")


def _correlation() -> Correlation:
    return Correlation(callback_url=_CALLBACK, interaction_id="int-1", ttl_deadline=datetime.now(UTC))


# --- What the ladder's end leaves (correlated reply) ----------------------------


async def test_ladder_forward_error_raises_and_does_not_dedupe(handler, channels, fake_redis: FakeRedis):
    # A failed submit check surfaces as AnswerForwardError from the ladder (which keeps the
    # correlation for the retry); the plugin lets it propagate and releases the wamid claim,
    # so Meta's redelivery re-runs the ladder.
    await _seed_pending()
    channels.inbound_error = AnswerForwardError("the question's submit check failed: boom")

    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(message_payload()))

    assert await _pending_intact(fake_redis)  # the ladder kept it (stub left it intact)
    assert _SEEN_KEY not in fake_redis.store  # NOT marked seen — the retry must not dedupe away


async def test_ladder_bridged_text_reply_acks_and_renders_bridge_text(handler, channels, fake_redis: FakeRedis):
    # A BRIDGED outcome (the ask is gone / a hard mismatch — the ladder already bridged
    # the reply internally, carrying the text under the wamid dedupe key) acks 200 and
    # keeps the wamid claimed. The channel supplies the faithful bridge text.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    result = await handler(signed_request(message_payload(text="yes please")))

    assert result.status_code == 200
    assert not await _pending_intact(fake_redis)  # released by the ladder (mirrored)
    assert _SEEN_KEY in fake_redis.store
    assert channels.inbound_calls[0].bridge.bridge_text == "yes please"
    assert channels.inbound_calls[0].bridge.provider_message_id == _WAMID

    # Meta redelivers the same wamid: dedupe short-circuits — the ladder is not consulted again.
    redelivery = await handler(signed_request(message_payload(text="yes please")))
    assert redelivery.status_code == 200
    assert len(channels.inbound_calls) == 1  # still once


async def test_a_reply_to_a_question_another_answer_closed_is_bridged_once_as_the_chats_own_message(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The ladder releases the closed ask and bridges the reply itself: the channel hands it what the
    # turn needs, bridges nothing beside it, and the next message is a plain one of the chat.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    await handler(signed_request(message_payload(wamid="wamid.LATE", text="me too")))
    await handler(signed_request(message_payload(wamid="wamid.NEXT", text="anyone there?")))

    (late,) = channels.inbound_calls
    assert (late.bridge.our_identity, late.bridge.client_address) == (PHONE_NUMBER_ID, WA_ID)
    assert (late.bridge.provider_message_id, late.bridge.bridge_text) == ("wamid.LATE", "me too")
    assert [call["provider_message_id"] for call in stub_app.conversations.accept_calls] == ["wamid.NEXT"]
    assert stub_app.conversations.rejected_calls == []


async def test_bridged_select_tap_renders_the_option_label(handler, channels, fake_redis: FakeRedis):
    # A select tap resolves to its option label in the channel, which is what the
    # ladder's bridge would carry when the interaction is terminally gone.
    await _seed_pending_select(options=["staging", "production"])
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    result = await handler(signed_request(interactive_payload(reply_id="int-1:1", title="production")))

    assert result.status_code == 200
    assert not await _pending_intact(fake_redis)  # released by the ladder (mirrored)
    assert channels.inbound_calls[0].answer == "production"  # the tap resolved to options[1]
    assert channels.inbound_calls[0].bridge.bridge_text == "production"
    assert channels.inbound_calls[0].bridge.provider_message_id == _WAMID
    assert _SEEN_KEY in fake_redis.store


async def test_bridged_form_renders_readable_fields(handler, channels, fake_redis: FakeRedis):
    # A completed Flow form's bridge text renders the submitted field/value pairs
    # readably (never a raw JSON dump), which the ladder would carry on a gone ask.
    await _seed_pending_form()
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    result = await handler(
        signed_request(form_reply_payload({"flow_token": ask_token("int-1"), "note": "looks good", "level": "7"}))
    )

    assert result.status_code == 200
    assert not await _pending_intact(fake_redis)  # released by the ladder (mirrored)
    assert channels.inbound_calls[0].answer == {"note": "looks good", "level": 7}  # coerced dict forwarded
    bridged = channels.inbound_calls[0].bridge.bridge_text
    assert "note: looks good" in bridged
    assert "level: 7" in bridged  # coerced to int, rendered as a labelled field line
    assert "{" not in bridged  # not a raw JSON dump
    assert channels.inbound_calls[0].bridge.provider_message_id == _WAMID


def test_render_empty_form_answer_bridges_a_non_empty_string():
    # A completed-but-empty Flow form renders no field lines; the fallback is a faithful
    # compact dump so the bridge is handed a non-blank string (the accept door rejects
    # blank text) and the reply is never dropped.
    pending = PendingQuestion(correlation=_correlation(), schema={"properties": {}})
    rendered = _render_answer_for_bridge({}, pending)
    assert rendered != ""
    assert rendered == "{}"


def test_render_form_answer_with_a_nested_value_uses_json_not_repr():
    # A non-scalar field value renders as compact JSON, not a Python ``repr``; a scalar
    # field is unchanged.
    pending = PendingQuestion(
        correlation=_correlation(),
        schema={"properties": {"tags": {"title": "Tags"}, "note": {"title": "Note"}}},
    )
    rendered = _render_answer_for_bridge({"tags": ["a", "b"], "note": "looks good"}, pending)
    assert 'Tags: ["a", "b"]' in rendered
    assert "['a', 'b']" not in rendered  # never a Python repr
    assert "Note: looks good" in rendered  # scalar rendering unchanged


def test_render_form_answer_with_a_boolean_renders_json_not_python_repr():
    # A boolean renders through JSON (``true``/``false``) — the same standard-faithful
    # convention the web channel uses — never Python's ``True``/``False`` repr, even
    # though ``bool`` is a subclass of ``int``. The source value stays a real bool: the
    # structured form carried alongside the text is untouched by rendering.
    pending = PendingQuestion(
        correlation=_correlation(),
        schema={"properties": {"subscribed": {"title": "Subscribed"}, "declined": {"title": "Declined"}}},
    )
    answer = {"subscribed": True, "declined": False}
    rendered = _render_answer_for_bridge(answer, pending)
    assert "Subscribed: true" in rendered
    assert "Declined: false" in rendered
    assert "True" not in rendered  # never a Python repr
    assert "False" not in rendered
    assert answer["subscribed"] is True  # unmutated real bools
    assert answer["declined"] is False


async def test_ladder_forward_error_does_not_bridge(handler, stub_app, channels, fake_redis: FakeRedis):
    # A raised AnswerForwardError must NOT be converted into a bridge:
    # the ladder kept the correlation and the plugin re-raises for Meta's retry.
    await _seed_pending()
    channels.inbound_error = AnswerForwardError("the question's submit check failed: boom")

    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(message_payload()))

    assert stub_app.conversations.accept_calls == []  # never bridged
    assert await _pending_intact(fake_redis)  # kept for the retry


async def test_text_ask_retry_kept_acks_and_keeps_correlation(handler, channels, fake_redis: FakeRedis):
    # RETRY_KEPT on a text ask (owns_retry_notice=False, so the CORE sent the participant
    # notice): the correlation is kept and the wamid stays claimed — redelivering the
    # same body would be rejected again.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT

    result = await handler(signed_request(message_payload()))

    assert result.status_code == 200
    assert channels.inbound_calls[0].bridge.owns_retry_notice is False  # core owns the text-ask notice
    assert await _pending_intact(fake_redis)  # kept — the human can reply again
    assert _SEEN_KEY in fake_redis.store
