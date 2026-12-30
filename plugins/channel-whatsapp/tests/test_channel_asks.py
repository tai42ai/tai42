"""``WhatsAppChannel.deliver`` and ``.notify`` fundamentals — outbound JSON, the
tier split, select rendering, reservation ordering, the correlation-free notify
path, sender_identity, and the send-failure retry classification."""

from __future__ import annotations

import json

import httpx
import pytest
from tai42_contract.channels import ChannelDeliveryError, ChannelNotification
from tai42_contract.interactions.models import (
    AnswerMismatchPolicy,
    AnswerWording,
    ChoiceWording,
    LineWording,
    Wording,
)
from tai42_kit.clients.testing import queued_response
from tai42_kit.conversations.pending_reply import PendingReplyExistsError

from tai42_channel_whatsapp.channel import WhatsAppChannel
from tai42_channel_whatsapp.client import send_message
from tai42_channel_whatsapp.connection import SendingNumber

from .conftest import (
    _MESSAGES_URL,
    _UNLISTED,
    ALLOWED_A,
    ALLOWED_B,
    CONNECTION_ID,
    PHONE_NUMBER_ID,
    FakeHttpx,
    FakeRedis,
    _accepted,
    make_connection,
    make_delivery,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")


async def test_deliver_sends_exact_outbound_json(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery())

    assert len(fake_httpx.calls) == 1
    call = fake_httpx.calls[0]
    assert call["url"] == _MESSAGES_URL
    assert call["json"] == {
        "messaging_product": "whatsapp",
        "to": ALLOWED_A,
        "type": "text",
        "text": {"body": "Deploy to prod?"},
    }
    assert call["headers"] == {"Authorization": "Bearer test-access-token"}


async def test_messages_url_derives_from_api_base_url(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("CHANNEL_WHATSAPP_API_BASE_URL", "http://127.0.0.1:9098/v23.0")
    reset_all_settings()
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery())

    assert fake_httpx.calls[0]["url"] == f"http://127.0.0.1:9098/v23.0/{PHONE_NUMBER_ID}/messages"


async def test_select_few_short_options_render_as_reply_buttons(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(answer_format="select", options=["staging", "production"], question="Which env?")
    )

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "interactive"
    interactive = payload["interactive"]
    assert interactive["type"] == "button"
    assert interactive["body"] == {"text": "Which env?"}
    # ids bind the tap to this exact ask (interaction id "int-1"), index 0-based.
    assert interactive["action"]["buttons"] == [
        {"type": "reply", "reply": {"id": "int-1:0", "title": "staging"}},
        {"type": "reply", "reply": {"id": "int-1:1", "title": "production"}},
    ]


async def test_select_many_options_render_as_interactive_list(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    options = [f"opt-{i}" for i in range(5)]  # >3 → past the button cap, within the list cap

    await WhatsAppChannel().deliver(make_delivery(answer_format="select", options=options, question="Pick one"))

    interactive = fake_httpx.calls[0]["json"]["interactive"]
    assert interactive["type"] == "list"
    assert interactive["body"] == {"text": "Pick one"}
    assert interactive["action"]["button"] == "Choose an option"
    rows = interactive["action"]["sections"][0]["rows"]
    assert rows == [{"id": f"int-1:{i}", "title": f"opt-{i}"} for i in range(5)]


async def test_select_choice_label_labels_the_list_opening_button(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A select ask's caller ``choice_label`` draws the list-opening button in place of the generic
    # default; the buttons/numbered shapes draw no opener.
    fake_httpx.responses.append(_accepted())
    options = [f"opt-{i}" for i in range(5)]

    await WhatsAppChannel().deliver(
        make_delivery(
            answer_format="select",
            options=options,
            question="Pick one",
            wording=Wording(choice=ChoiceWording(label="See plans")),
        )
    )

    interactive = fake_httpx.calls[0]["json"]["interactive"]
    assert interactive["type"] == "list"
    assert interactive["action"]["button"] == "See plans"


async def test_select_choice_label_over_cap_refused_before_reserve_or_send(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    from tai42_contract.channels import ChannelInputError

    # The cap is the medium's for the list button, so the guard runs before the reservation and send
    # regardless of the shape (here 2 options would render as buttons, which draw no opener).
    with pytest.raises(ChannelInputError, match="list button"):
        await WhatsAppChannel().deliver(
            make_delivery(
                answer_format="select",
                options=["a", "b"],
                question="Pick",
                wording=Wording(choice=ChoiceWording(label="z" * 21)),
            )
        )

    assert fake_httpx.calls == []
    assert f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}" not in fake_redis.store


async def test_select_reply_hint_draws_on_numbered_fallback(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A select ask forced past the interactive caps to numbered text draws the caller's
    # ``choice.reply_hint`` as the type-an-option line in place of the generic default.
    fake_httpx.responses.append(_accepted())
    options = ["short", "x" * 25]  # an over-cap option forces numbered text

    await WhatsAppChannel().deliver(
        make_delivery(
            answer_format="select",
            options=options,
            question="Which env?",
            wording=Wording(choice=ChoiceWording(reply_hint="Reply with a number.")),
        )
    )

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "text"
    assert payload["text"]["body"].endswith("Reply with a number.")
    assert "Reply with the text of one option." not in payload["text"]["body"]


async def test_select_long_option_title_forces_numbered_fallback(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    # An option longer than the list row-title cap (24) forces the numbered-text
    # fallback for the WHOLE ask — never a truncated title.
    options = ["short", "x" * 25]

    await WhatsAppChannel().deliver(make_delivery(answer_format="select", options=options, question="Which env?"))

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "text"
    assert payload["text"]["body"] == f"Which env?\n1. short\n2. {'x' * 25}\nReply with the text of one option."


async def test_select_over_list_cap_count_forces_numbered_fallback(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    options = [f"o{i}" for i in range(11)]  # >10 rows → past the list cap

    await WhatsAppChannel().deliver(make_delivery(answer_format="select", options=options, question="Many?"))

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "text"
    assert payload["text"]["body"].startswith("Many?\n1. o0")
    assert payload["text"]["body"].endswith("Reply with the text of one option.")


async def test_select_long_question_forces_numbered_fallback(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    # A question past the interactive body cap (1024) cannot ride an interactive
    # message body — the numbered-text fallback carries it.
    question = "q" * 1025

    await WhatsAppChannel().deliver(make_delivery(answer_format="select", options=["a", "b"], question=question))

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "text"
    assert payload["text"]["body"].startswith(question)
    assert payload["text"]["body"].endswith("Reply with the text of one option.")


async def test_select_duplicate_titles_fall_from_buttons_to_list(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    # Reply-button titles must be unique; duplicate option text uses a list (whose
    # rows are keyed by unique id, not title) rather than a rejected button send.
    options = ["yes", "yes"]

    await WhatsAppChannel().deliver(make_delivery(answer_format="select", options=options, question="Sure?"))

    interactive = fake_httpx.calls[0]["json"]["interactive"]
    assert interactive["type"] == "list"
    assert interactive["action"]["sections"][0]["rows"] == [
        {"id": "int-1:0", "title": "yes"},
        {"id": "int-1:1", "title": "yes"},
    ]


async def test_select_reservation_carries_options_and_interaction_id(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(answer_format="select", options=["staging", "production"], question="Which env?")
    )

    stored = json.loads(fake_redis.store[f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"])
    assert stored["options"] == ["staging", "production"]
    assert stored["interaction_id"] == "int-1"


async def test_select_reservation_carries_on_mismatch_and_wording(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # The reservation copies the ask's digression policy and the whole per-send wording catalogue
    # from the delivery, so the shared answer ladder reads them off the stored record and draws the
    # caller's refusal sentence when it notifies.
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(
            answer_format="select",
            options=["staging", "production"],
            question="Which env?",
            on_mismatch=AnswerMismatchPolicy.BRIDGE,
            wording=Wording(answer=AnswerWording(rejected="Pick staging or production. {reason}")),
        )
    )

    stored = json.loads(fake_redis.store[f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"])
    assert stored["on_mismatch"] == "bridge"
    assert stored["wording"]["answer"]["rejected"] == "Pick staging or production. {reason}"


async def test_text_reservation_defaults_on_mismatch_retry_and_no_wording(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A plain ask that set neither keeps the safe default policy and carries no wording.
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(answer_format="text", question="Deploy?"))

    stored = json.loads(fake_redis.store[f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"])
    assert stored["on_mismatch"] == "retry"
    assert "wording" not in stored


async def test_plain_text_ask_sends_body_only(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(answer_format="text", question="Deploy to prod?"))

    payload = fake_httpx.calls[0]["json"]
    assert payload["type"] == "text"
    assert payload["text"]["body"] == "Deploy to prod?"


async def test_text_ask_shows_its_suggested_replies_as_buttons(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(answer_format="text", options=["Yes", "Later"], question="Ready?"))

    interactive = fake_httpx.calls[0]["json"]["interactive"]
    assert interactive["type"] == "button"
    assert interactive["body"] == {"text": "Ready?"}
    assert interactive["action"]["buttons"] == [
        {"type": "reply", "reply": {"id": "int-1:0", "title": "Yes"}},
        {"type": "reply", "reply": {"id": "int-1:1", "title": "Later"}},
    ]
    # A tap answers through the option list the reservation keeps.
    stored = json.loads(fake_redis.store[f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"])
    assert (stored["options"], stored["interaction_id"]) == (["Yes", "Later"], "int-1")


async def test_text_ask_with_more_suggested_replies_is_a_list(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(answer_format="text", options=["a", "b", "c", "d"], question="Which?")
    )

    interactive = fake_httpx.calls[0]["json"]["interactive"]
    assert interactive["type"] == "list"
    assert interactive["action"]["button"] == "Choose an option"
    assert [row["title"] for row in interactive["action"]["sections"][0]["rows"]] == ["a", "b", "c", "d"]


async def test_text_ask_list_opens_with_the_callers_label(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(
            answer_format="text",
            options=["a", "b", "c", "d"],
            question="Which?",
            wording=Wording(choice=ChoiceWording(label="Suggestions")),
        )
    )

    assert fake_httpx.calls[0]["json"]["interactive"]["action"]["button"] == "Suggestions"


async def test_text_ask_with_a_long_suggested_reply_is_numbered_text(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(
        make_delivery(
            answer_format="text",
            options=["short", "x" * 25],
            question="Which?",
            wording=Wording(choice=ChoiceWording(reply_hint="Or write your own.")),
        )
    )

    body = fake_httpx.calls[0]["json"]["text"]["body"]
    assert body == f"Which?\n1. short\n2. {'x' * 25}\nOr write your own."


# --- A question longer than one message --------------------------------------


def _text_bodies(fake_httpx: FakeHttpx) -> list[str]:
    assert {call["json"]["type"] for call in fake_httpx.calls} == {"text"}
    return [call["json"]["text"]["body"] for call in fake_httpx.calls]


_LONG_QUESTION = "word " * 1000  # 5000 characters


async def test_a_long_text_question_goes_out_in_pieces_with_a_hold_between(
    stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    fake_httpx.responses.extend([_accepted("wamid.P1"), _accepted("wamid.P2")])

    outcome = await WhatsAppChannel().deliver(make_delivery(answer_format="text", question=_LONG_QUESTION))

    bodies = _text_bodies(fake_httpx)
    assert "".join(bodies) == _LONG_QUESTION
    assert all(len(body) <= WhatsAppChannel.max_message_chars for body in bodies)
    assert outcome.message_ids == ["wamid.P1", "wamid.P2"]
    kinds = [event for event in fake_httpx.events if event[0] in ("http_post", "await_delivery")]
    assert kinds == [("http_post", _MESSAGES_URL), ("await_delivery", "wamid.P1"), ("http_post", _MESSAGES_URL)]


async def test_a_long_choice_question_carries_its_options_on_the_last_piece(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    fake_httpx.responses.extend([_accepted("wamid.P1"), _accepted("wamid.P2")])

    await WhatsAppChannel().deliver(
        make_delivery(answer_format="select", options=["yes", "no"], question=_LONG_QUESTION)
    )

    first, last = _text_bodies(fake_httpx)
    assert "1. yes" not in first
    assert last.endswith("\n1. yes\n2. no\nReply with the text of one option.")


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_a_long_link_question_carries_its_link_on_the_last_piece(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    fake_httpx.responses.extend([_accepted("wamid.P1"), _accepted("wamid.P2")])
    delivery = make_delivery(answer_format=answer_format, question=_LONG_QUESTION)

    outcome = await WhatsAppChannel().deliver(delivery)

    first, last = _text_bodies(fake_httpx)
    assert delivery.callback_url not in first
    assert last.endswith(f"Answer here: {delivery.callback_url}")
    assert outcome.message_ids == ["wamid.P1", "wamid.P2"]


async def test_a_piece_that_fails_releases_the_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.extend([_accepted("wamid.P1"), httpx.ConnectError("boom")])

    with pytest.raises(ChannelDeliveryError, match="transport"):
        await WhatsAppChannel().deliver(make_delivery(answer_format="text", question=_LONG_QUESTION))

    assert not fake_redis.store


async def test_reserve_precedes_send(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery())

    kinds = [kind for kind, _ in fake_redis.events]
    assert kinds.index("redis_set") < kinds.index("http_post")


async def test_second_concurrent_question_rejected_loudly(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())
    await WhatsAppChannel().deliver(make_delivery())

    with pytest.raises(PendingReplyExistsError) as excinfo:
        await WhatsAppChannel().deliver(make_delivery(interaction_id="int-2"))

    assert isinstance(excinfo.value, ChannelDeliveryError)
    assert len(fake_httpx.calls) == 1  # no second send happened


async def test_send_rejection_raises_and_releases_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(400, json={"error": {"code": 131009, "message": "Invalid recipient"}}))

    with pytest.raises(ChannelDeliveryError, match=r"HTTP 400.*131009"):
        await WhatsAppChannel().deliver(make_delivery())

    # The pair was released — a follow-up deliver succeeds.
    fake_httpx.responses.append(_accepted())
    await WhatsAppChannel().deliver(make_delivery())


async def test_send_rejection_detail_bounded_for_non_json_body(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(502, text="<html>" + "x" * 2000 + "</html>"))

    with pytest.raises(ChannelDeliveryError, match="HTTP 502") as excinfo:
        await WhatsAppChannel().deliver(make_delivery())

    assert len(str(excinfo.value)) < 600  # detail capped at 500 chars


async def test_transport_failure_raises_and_releases_reservation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(httpx.ConnectError("boom"))

    with pytest.raises(ChannelDeliveryError, match="transport") as excinfo:
        await WhatsAppChannel().deliver(make_delivery())

    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)
    fake_httpx.responses.append(_accepted())
    await WhatsAppChannel().deliver(make_delivery())


async def test_allowlisted_recipient_sends_and_correlates_to_it(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(recipient=ALLOWED_B))

    assert fake_httpx.calls[0]["json"]["to"] == ALLOWED_B
    # The reservation is keyed per recipient — the pair uses the actual target.
    assert list(fake_redis.store) == [f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_B}"]


async def test_a_typed_number_is_sent_as_typed_and_reserved_under_its_digits(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The reply's sender is named in digits, so the question waits under them.
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(recipient="+1 (555) 123-0001"))

    assert fake_httpx.calls[0]["json"]["to"] == "+1 (555) 123-0001"
    assert list(fake_redis.store) == [f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{ALLOWED_A}"]


async def test_no_recipient_rejected_no_default(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # This channel has no operator default recipient — a recipientless ask is refused.
    with pytest.raises(ChannelDeliveryError, match="no default recipient"):
        await WhatsAppChannel().deliver(make_delivery(recipient=None))

    assert not fake_httpx.calls
    assert not fake_redis.store


async def test_freeform_unlisted_recipient_sends_and_correlates(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A question is a FREEFORM send: freeform delivery to an unlisted recipient is
    # not fenced by the allowlist — Meta's own 24-hour window is the fence. An
    # unlisted recipient sends and reserves.
    fake_httpx.responses.append(_accepted())

    await WhatsAppChannel().deliver(make_delivery(recipient=_UNLISTED))

    assert fake_httpx.calls[0]["json"]["to"] == _UNLISTED
    assert list(fake_redis.store) == [f"channel:whatsapp:pending:{PHONE_NUMBER_ID}:{_UNLISTED}"]


async def test_deliver_missing_default_connection_raises_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_WHATSAPP_DEFAULT_CONNECTION")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_WHATSAPP_DEFAULT_CONNECTION"):
        await WhatsAppChannel().deliver(make_delivery())

    assert not fake_httpx.calls  # nothing sent
    assert not fake_redis.store  # nothing reserved
    assert not fake_redis.events  # no HTTP call and no Redis write at all


async def test_deliver_from_a_refused_connection_carries_its_text_before_any_work(
    stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    stub_app.connectors.refuse(CONNECTION_ID, "The connection was refused by the service.")

    with pytest.raises(ChannelDeliveryError, match="The connection was refused by the service") as refused:
        await WhatsAppChannel().deliver(make_delivery())

    assert refused.value.retryable is False
    assert not fake_redis.events  # no HTTP call and no Redis write at all


async def test_accepted_response_without_id_raises(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(200, json={"messages": [{}]}))

    with pytest.raises(ChannelDeliveryError, match="no message id"):
        await WhatsAppChannel().deliver(make_delivery())


async def test_accepted_response_empty_messages_raises(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(queued_response(200, json={"messages": []}))

    with pytest.raises(ChannelDeliveryError, match="no message id"):
        await WhatsAppChannel().deliver(make_delivery())


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_link_send_skips_reservation(answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted())

    delivery = make_delivery(answer_format=answer_format)
    await WhatsAppChannel().deliver(delivery)

    assert len(fake_httpx.calls) == 1
    body = fake_httpx.calls[0]["json"]["text"]["body"]
    assert delivery.question in body
    assert delivery.callback_url in body  # plain tappable link
    assert not fake_redis.store  # no reservation, no correlation
    assert not [event for event in fake_redis.events if event[0] == "redis_set"]


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_answer_controls_are_not_drawn_on_whatsapp(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # WhatsApp draws a Tier-1 ask as a TEXT link, not a button, so it draws NO answer controls:
    # the open/confirm labels belong to the surfaces that have those buttons (Telegram, the callback
    # page). The send is the plain text link exactly as without them — never a button, never a raise.
    fake_httpx.responses.append(_accepted())
    delivery = make_delivery(
        answer_format=answer_format,
        wording=Wording(answer=AnswerWording(open="Open it", confirm="Yes please")),
    )
    await WhatsAppChannel().deliver(delivery)

    call = fake_httpx.calls[0]["json"]
    assert call["type"] == "text"  # a plain text link, no interactive button
    assert delivery.callback_url in call["text"]["body"]
    assert "Open it" not in call["text"]["body"]


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_answer_link_line_is_the_caller_sentence_with_the_url(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A Tier-1 ask draws the caller's ``lines.answer_link`` with the callback link substituted for
    # its ``{url}`` token in place of the generic default line.
    fake_httpx.responses.append(_accepted())
    delivery = make_delivery(
        answer_format=answer_format,
        wording=Wording(lines=LineWording(answer_link="Tap to answer: {url}")),
    )
    await WhatsAppChannel().deliver(delivery)

    body = fake_httpx.calls[0]["json"]["text"]["body"]
    assert body == f"{delivery.question}\n\nTap to answer: {delivery.callback_url}"


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_answer_link_line_defaults_when_absent(
    answer_format: str, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # Absent a caller line, the generic "Answer here: {url}" default carries the callback link.
    fake_httpx.responses.append(_accepted())
    delivery = make_delivery(answer_format=answer_format)
    await WhatsAppChannel().deliver(delivery)

    body = fake_httpx.calls[0]["json"]["text"]["body"]
    assert body == f"{delivery.question}\n\nAnswer here: {delivery.callback_url}"


async def test_text_ask_answer_reply_hint_is_not_drawn_on_whatsapp(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A text ask sends a plain message; WhatsApp has no reply-input chrome to label, so an
    # ``answer.reply_hint`` is carried without drawing anything — the body is the question verbatim.
    fake_httpx.responses.append(_accepted())
    delivery = make_delivery(answer_format="text", wording=Wording(answer=AnswerWording(reply_hint="Type here")))
    await WhatsAppChannel().deliver(delivery)

    call = fake_httpx.calls[0]["json"]
    assert call["type"] == "text"
    assert call["text"]["body"] == delivery.question


async def test_notify_sends_plain_body_without_correlation(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted("wamid.N"))

    outcome = await WhatsAppChannel().notify(ChannelNotification(message="Deploy finished.", recipient=ALLOWED_A))

    assert outcome.message_ids == ["wamid.N"]
    call = fake_httpx.calls[0]
    assert call["url"] == _MESSAGES_URL
    assert call["json"] == {
        "messaging_product": "whatsapp",
        "to": ALLOWED_A,
        "type": "text",
        "text": {"body": "Deploy finished."},
    }
    # Fire-and-forget: no reservation, no Redis write of any kind.
    assert not fake_redis.store
    assert not [event for event in fake_redis.events if event[0] == "redis_set"]


async def test_notify_returns_wamid(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    fake_httpx.responses.append(_accepted("wamid.RET"))

    outcome = await WhatsAppChannel().notify(ChannelNotification(message="Done.", recipient=ALLOWED_A))

    assert outcome.message_ids == ["wamid.RET"]


async def test_notify_freeform_unlisted_recipient_sends(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A freeform notify is unfenced by the allowlist (Meta's window is the fence):
    # an unlisted recipient sends.
    fake_httpx.responses.append(_accepted("wamid.FREE"))

    outcome = await WhatsAppChannel().notify(ChannelNotification(message="Heads up.", recipient=_UNLISTED))

    assert outcome.message_ids == ["wamid.FREE"]
    assert fake_httpx.calls[0]["json"]["to"] == _UNLISTED
    assert not fake_redis.store  # notify never touches the correlation store


async def test_notify_no_recipient_and_no_sender_identity_rejected(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    with pytest.raises(ChannelDeliveryError, match="no default recipient"):
        await WhatsAppChannel().notify(ChannelNotification(message="Heads up."))

    assert not fake_httpx.calls


async def test_notify_missing_default_connection_raises_before_any_work(
    fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.delenv("CHANNEL_WHATSAPP_DEFAULT_CONNECTION")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="set CHANNEL_WHATSAPP_DEFAULT_CONNECTION"):
        await WhatsAppChannel().notify(ChannelNotification(message="Heads up.", recipient=ALLOWED_A))

    assert not fake_httpx.calls
    assert not fake_redis.store


async def test_notify_sender_identity_sends_from_it_and_bypasses_allowlist(
    stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # sender_identity present: send FROM that phone_number_id to the recipient
    # VERBATIM, the recipient allowlist NOT consulted (recipient is off-allowlist).
    stub_app.connectors.hold(make_connection("conn-other", "20000000000009"))
    fake_httpx.responses.append(_accepted("wamid.BRIDGE"))

    outcome = await WhatsAppChannel().notify(
        ChannelNotification(message="Reply.", recipient="15559999999", sender_identity="20000000000009")
    )

    assert outcome.message_ids == ["wamid.BRIDGE"]
    call = fake_httpx.calls[0]
    assert call["url"] == "https://graph.facebook.com/v23.0/20000000000009/messages"  # sent from the routed identity
    assert call["json"]["to"] == "15559999999"  # delivered to the initiator despite not being allowlisted
    assert not fake_redis.store  # fire-and-forget, no correlation


async def test_notify_no_sender_identity_uses_default_freeform_unfenced(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # sender_identity absent: the default connection's number sends, and a
    # FREEFORM notify to an unlisted recipient is not fenced by the allowlist.
    fake_httpx.responses.append(_accepted("wamid.UNL"))
    outcome = await WhatsAppChannel().notify(ChannelNotification(message="Reply.", recipient=_UNLISTED))
    assert outcome.message_ids == ["wamid.UNL"]
    assert fake_httpx.calls[0]["url"] == _MESSAGES_URL  # the default phone_number_id
    assert fake_httpx.calls[0]["json"]["to"] == _UNLISTED

    fake_httpx.responses.append(_accepted("wamid.DEF"))
    outcome = await WhatsAppChannel().notify(ChannelNotification(message="Reply.", recipient=ALLOWED_A))
    assert outcome.message_ids == ["wamid.DEF"]
    assert fake_httpx.calls[1]["json"]["to"] == ALLOWED_A


async def test_notify_sender_identity_without_recipient_raises(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A bridge reply always carries the initiator's wa_id; with none there is no
    # target and no operator default — refuse loudly.
    with pytest.raises(ChannelDeliveryError, match="no recipient requested"):
        await WhatsAppChannel().notify(ChannelNotification(message="Reply.", sender_identity="20000000000009"))

    assert not fake_httpx.calls


async def test_notify_two_numbers_each_send_from_their_own(stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # Each sender_identity replies from its own number, with that number's token.
    stub_app.connectors.hold(make_connection("conn-a", "30000000000001", access_token="token-a"))
    stub_app.connectors.hold(make_connection("conn-b", "30000000000002", access_token="token-b"))
    fake_httpx.responses.append(_accepted("wamid.A"))
    fake_httpx.responses.append(_accepted("wamid.B"))

    await WhatsAppChannel().notify(
        ChannelNotification(message="From A.", recipient="15551110000", sender_identity="30000000000001")
    )
    await WhatsAppChannel().notify(
        ChannelNotification(message="From B.", recipient="15552220000", sender_identity="30000000000002")
    )

    assert fake_httpx.calls[0]["url"] == "https://graph.facebook.com/v23.0/30000000000001/messages"
    assert fake_httpx.calls[0]["json"]["to"] == "15551110000"
    assert fake_httpx.calls[1]["url"] == "https://graph.facebook.com/v23.0/30000000000002/messages"
    assert fake_httpx.calls[1]["json"]["to"] == "15552220000"
    assert [call["headers"]["Authorization"] for call in fake_httpx.calls] == ["Bearer token-a", "Bearer token-b"]


async def test_notify_rejection_raises_delivery_error(fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A synchronous non-2xx (e.g. an invalid recipient) surfaces as the loud error;
    # the 24h-window failure is usually async — see the status-webhook test path.
    fake_httpx.responses.append(
        queued_response(400, json={"error": {"code": 131047, "message": "Re-engagement message"}})
    )

    with pytest.raises(ChannelDeliveryError, match=r"HTTP 400.*131047"):
        await WhatsAppChannel().notify(ChannelNotification(message="Heads up.", recipient=ALLOWED_A))

    assert not fake_redis.store  # notify never touches the correlation store


# --- Send-failure classification (the caller's retry decision) ----------------


@pytest.mark.parametrize(
    ("queued", "retryable", "retry_after"),
    [
        pytest.param(httpx.ConnectError("boom"), True, None, id="transport"),
        pytest.param(queued_response(500, json={"error": {"code": 1}}), True, None, id="500"),
        pytest.param(queued_response(503, text="<html>down</html>"), True, None, id="503-html"),
        pytest.param(
            queued_response(503, text="<html>down</html>", headers={"Retry-After": "7"}), True, 7.0, id="503-seconds"
        ),
        pytest.param(
            queued_response(429, json={"error": {"code": 130429}}, headers={"Retry-After": "7"}),
            True,
            7.0,
            id="429-seconds",
        ),
        pytest.param(
            queued_response(
                429, json={"error": {"code": 130429}}, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
            ),
            True,
            0.0,
            id="429-past-http-date",
        ),
        pytest.param(
            queued_response(503, text="<html>down</html>", headers={"Retry-After": "soon"}),
            True,
            None,
            id="503-unreadable",
        ),
        pytest.param(queued_response(408, text="<html>timeout</html>"), True, None, id="408"),
        pytest.param(queued_response(429, json={"error": {"code": 130429}}), True, None, id="429-no-header"),
        pytest.param(
            queued_response(400, json={"error": {"code": 80007, "message": "rate limit"}}), True, None, id="80007"
        ),
        pytest.param(
            queued_response(400, json={"error": {"code": 131030, "message": "not in allowed list"}}),
            False,
            None,
            id="131030",
        ),
        pytest.param(
            queued_response(400, json={"error": {"code": 131047, "message": "re-engagement"}}), False, None, id="131047"
        ),
        pytest.param(queued_response(401, json={"error": {"code": 190, "message": "expired"}}), False, None, id="401"),
        pytest.param(queued_response(400, text="<html>nope</html>"), False, None, id="unparseable-4xx"),
        pytest.param(queued_response(200, json={"messages": []}), False, None, id="accepted-without-id"),
    ],
)
async def test_send_failure_carries_its_retry_classification(
    queued: httpx.Response | Exception,
    retryable: bool,
    retry_after: float | None,
    fake_httpx: FakeHttpx,
    number: SendingNumber,
):
    # The send seam classifies once; the central caller owns the retry loop.
    fake_httpx.responses.append(queued)

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await send_message(number, ALLOWED_A, "hi")

    assert excinfo.value.retryable is retryable
    assert excinfo.value.retry_after == retry_after


async def test_non_dict_json_body_uses_raw_text_and_stays_non_retryable(fake_httpx: FakeHttpx, number: SendingNumber):
    # A body that is valid JSON but NOT an object (a bare string or array) has no
    # ``error`` map — the raw response text carries the detail (never a bare
    # code=None message=None), and a 400 without a rate-limit code stays non-retryable.
    fake_httpx.responses.append(queued_response(400, json=["oops", 1]))

    with pytest.raises(ChannelDeliveryError, match="HTTP 400") as excinfo:
        await send_message(number, ALLOWED_A, "hi")

    assert "oops" in str(excinfo.value)  # the raw JSON body text
    assert "code=None" not in str(excinfo.value)
    assert excinfo.value.retryable is False


async def test_non_dict_error_value_uses_raw_text_and_stays_non_retryable(fake_httpx: FakeHttpx, number: SendingNumber):
    # An object body whose ``error`` is NOT a map (a bare string or null) has no
    # ``error.code``/``error.message`` to read — the raw response text carries the
    # detail (a ``ChannelDeliveryError``, never an AttributeError leaking out of
    # ``_error_detail``), and a 400 without a rate-limit code stays non-retryable.
    fake_httpx.responses.append(queued_response(400, json={"error": "forbidden"}))

    with pytest.raises(ChannelDeliveryError, match="HTTP 400") as excinfo:
        await send_message(number, ALLOWED_A, "hi")

    assert "forbidden" in str(excinfo.value)  # the raw JSON body text
    assert "code=None" not in str(excinfo.value)
    assert excinfo.value.retryable is False


async def test_error_detail_surfaces_every_documented_graph_field(fake_httpx: FakeHttpx, number: SendingNumber):
    # The vendor's full error object is kept, in Meta's documented field order, none
    # dropped: each present field a name=<render> token (repr for a scalar, compact
    # sorted JSON for error_data), joined by one space — the operator's diagnostic.
    body = {
        "error": {
            "code": 131009,
            "error_subcode": 4016011,
            "type": "OAuthException",
            "message": "bad flow",
            "error_user_title": "Title",
            "error_user_msg": "User message",
            "error_data": {"z": 1, "a": 2},
            "fbtrace_id": "trace-xyz",
        }
    }
    fake_httpx.responses.append(queued_response(400, json=body))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await send_message(number, ALLOWED_A, "hi")

    assert (
        "code=131009 error_subcode=4016011 type='OAuthException' message='bad flow' "
        "error_user_title='Title' error_user_msg='User message' error_data={\"a\":2,\"z\":1} "
        "fbtrace_id='trace-xyz'"
    ) in str(excinfo.value)
