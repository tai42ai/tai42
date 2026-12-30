"""Slack channel delivery: post/ask/answer payloads, recipient allowlisting,
correlation storage, form delivery through modal blocks, and a settled question's release.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from tai42_contract.channels import (
    ChannelAddressError,
    ChannelDeliveryError,
    ChannelInputError,
    ChannelSettlement,
)
from tai42_contract.interactions.models import (
    AnswerMismatchPolicy,
    FieldElement,
    FormData,
    FormOption,
    FormPage,
    MediaItem,
    MediaKind,
    Wording,
)
from tai42_kit.clients.impl.http import HttpxClient
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.conversations.pending_reply import seconds_until
from tai42_kit.settings import reset_all_settings

from tai42_channel_slack.blocks import (
    SELECT_ACTION_PREFIX,
)
from tai42_channel_slack.channel import SlackChannel
from tai42_channel_slack.correlation import get_question, get_view, open_view
from tai42_channel_slack.form_blocks import slack_instant
from tai42_channel_slack.forms import decode_open_value, start_view

from .conftest import (
    TEST_ALLOWED_RECIPIENT,
    TEST_BOT_TOKEN,
    TEST_DEFAULT_RECIPIENT,
    TEST_WORKSPACE_ID,
    _ok_response,
    make_connection,
    make_delivery,
)

_FORM_SCHEMA = {
    "type": "object",
    "properties": {"full_name": {"type": "string", "title": "Full name"}},
    "required": ["full_name"],
}


_FORM_KEY = "channel:slack:form:int-1"
_PICTURE = MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="a diagram")


pytestmark = pytest.mark.usefixtures("slack_env", "connectors")


def _payload(http_script) -> dict[str, Any]:
    return json.loads(http_script.requests[-1].content)


def _drawn(payload: dict[str, Any]) -> str:
    """The text Slack draws of a message: its sections, in order."""
    return "\n".join(block["text"]["text"] for block in payload["blocks"] if block["type"] == "section")


def _reply_and_deadline(delivery) -> str:
    return f"Reply in this thread. Deadline: {slack_instant(delivery.timeout_at, delivery.time_zone)}"


async def test_post_message_payload_shape(http_script, fake_redis):
    http_script.results.append(_ok_response())

    await SlackChannel().deliver(make_delivery())

    (request,) = http_script.requests
    assert str(request.url) == "https://slack.com/api/chat.postMessage"
    assert request.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    payload = json.loads(request.content)
    assert payload["channel"] == TEST_DEFAULT_RECIPIENT
    assert payload["text"].startswith("Deploy to production?")


async def test_post_message_url_derives_from_api_base_url(http_script, fake_redis, monkeypatch):
    # An overridden CHANNEL_SLACK_API_BASE_URL (a stub origin in e2e) is where
    # chat.postMessage is addressed — the send URL derives from the setting.
    monkeypatch.setenv("CHANNEL_SLACK_API_BASE_URL", "http://127.0.0.1:9099/api")
    reset_all_settings()
    http_script.results.append(_ok_response())

    await SlackChannel().deliver(make_delivery())

    (request,) = http_script.requests
    assert str(request.url) == "http://127.0.0.1:9099/api/chat.postMessage"


async def test_no_requested_recipient_sends_to_default(http_script, fake_redis):
    http_script.results.append(_ok_response())

    await SlackChannel().deliver(make_delivery(recipient=None))

    payload = json.loads(http_script.requests[0].content)
    assert payload["channel"] == TEST_DEFAULT_RECIPIENT


async def test_allowlisted_recipient_sends_to_it(http_script, fake_redis):
    http_script.results.append(_ok_response())

    await SlackChannel().deliver(make_delivery(recipient=TEST_ALLOWED_RECIPIENT))

    payload = json.loads(http_script.requests[0].content)
    assert payload["channel"] == TEST_ALLOWED_RECIPIENT


@pytest.mark.parametrize(
    "recipient",
    [
        pytest.param("C0UNLISTED", id="unknown-id"),
        # The default recipient is trusted only when the OPERATOR falls back
        # to it; a CALLER naming it is gated by the allowlist like any other
        # requested value.
        pytest.param(TEST_DEFAULT_RECIPIENT, id="default-not-allowlisted"),
    ],
)
async def test_unlisted_recipient_refused_nothing_sent(http_script, fake_redis, recipient):
    with pytest.raises(ChannelDeliveryError, match="not on CHANNEL_SLACK_ALLOWED_RECIPIENTS"):
        await SlackChannel().deliver(make_delivery(recipient=recipient))

    assert http_script.requests == []
    assert fake_redis.store == {}


async def test_empty_allowlist_refuses_every_requested_recipient(http_script, fake_redis, monkeypatch):
    monkeypatch.setenv("CHANNEL_SLACK_ALLOWED_RECIPIENTS", "")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="refusing to send"):
        await SlackChannel().deliver(make_delivery(recipient=TEST_ALLOWED_RECIPIENT))

    assert http_script.requests == []


async def test_no_recipient_and_no_default_raises_naming_env_var(http_script, fake_redis, monkeypatch):
    # Neither a caller-requested recipient nor an operator default: nowhere to
    # deliver, so this operator misconfiguration is a delivery failure —
    # ChannelDeliveryError naming the env var, raised before any request.
    monkeypatch.delenv("CHANNEL_SLACK_DEFAULT_RECIPIENT")
    reset_all_settings()

    with pytest.raises(ChannelDeliveryError, match="CHANNEL_SLACK_DEFAULT_RECIPIENT"):
        await SlackChannel().deliver(make_delivery(recipient=None))

    assert http_script.requests == []


async def test_ok_true_stores_correlation_with_budget_ttl(http_script, fake_redis):
    http_script.results.append(_ok_response(ts="123.456"))
    delivery = make_delivery()

    await SlackChannel().deliver(delivery)

    key = f"channel:slack:corr:{TEST_WORKSPACE_ID}:{TEST_DEFAULT_RECIPIENT}:123.456"
    # The corr value is the contract Correlation as JSON.
    record = json.loads(fake_redis.store[key])
    assert record["callback_url"] == delivery.callback_url
    assert record["interaction_id"] == delivery.interaction_id
    assert fake_redis.ttls[key] == seconds_until(delivery.timeout_at)


async def test_ok_false_raises_with_slack_error_and_writes_nothing(http_script, fake_redis):
    # Slack answers HTTP 200 even for a failed send — the JSON ok field is the
    # only success signal.
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))

    with pytest.raises(ChannelDeliveryError, match="channel_not_found"):
        await SlackChannel().deliver(make_delivery())

    assert fake_redis.store == {}


async def test_ok_false_surfaces_every_documented_field(http_script, fake_redis):
    # chat.postMessage routes its ok:false body through the one _error_detail helper:
    # every documented field is kept in Slack's fixed order, none dropped, each a
    # name=<render> token (repr for a scalar, compact sorted JSON for
    # response_metadata, which carries the per-field validation messages).
    body = {
        "ok": False,
        "error": "invalid_blocks",
        "warning": "missing_charset",
        "needed": "chat:write",
        "provided": "chat:read",
        "response_metadata": {"messages": ["[ERROR] invalid block", "[WARN] deprecated"]},
    }
    http_script.results.append(httpx.Response(200, json=body))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await SlackChannel().deliver(make_delivery())

    assert (
        "chat.postMessage failed: error='invalid_blocks' warning='missing_charset' "
        "needed='chat:write' provided='chat:read' "
        'response_metadata={"messages":["[ERROR] invalid block","[WARN] deprecated"]}'
    ) in str(excinfo.value)


async def test_ok_false_simple_body_renders_only_present_fields(http_script, fake_redis):
    # A body carrying only error renders that one token and nothing else.
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "not_authed"}))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await SlackChannel().deliver(make_delivery())

    assert "chat.postMessage failed: error='not_authed'" in str(excinfo.value)


@pytest.mark.parametrize("status", [429, 500])
async def test_non_200_status_raises(http_script, fake_redis, status):
    http_script.results.append(httpx.Response(status, json={"ok": False}))

    with pytest.raises(ChannelDeliveryError, match=f"HTTP {status}"):
        await SlackChannel().deliver(make_delivery())


async def test_non_json_200_body_raises(http_script, fake_redis):
    http_script.results.append(httpx.Response(200, text="not json"))

    with pytest.raises(ChannelDeliveryError, match="non-JSON body"):
        await SlackChannel().deliver(make_delivery())


async def test_transport_error_wraps_into_delivery_error(http_script, fake_redis):
    http_script.results.append(httpx.ConnectError("boom"))

    with pytest.raises(ChannelDeliveryError, match="transport failure") as excinfo:
        await SlackChannel().deliver(make_delivery())

    assert isinstance(excinfo.value.__cause__, httpx.ConnectError)


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_formats_link_only_no_correlation(http_script, fake_redis, answer_format):
    # A Tier-1 format is answered by its link: no correlation write, no threaded reply expected.
    http_script.results.append(_ok_response())
    delivery = make_delivery(answer_format=answer_format)

    await SlackChannel().deliver(delivery)

    text = json.loads(http_script.requests[0].content)["text"]
    assert f"Answer here: <{delivery.callback_url}>" in text
    assert slack_instant(delivery.timeout_at, delivery.time_zone) in text
    assert "Reply in this thread" not in text
    assert "Options:" not in text
    assert fake_redis.store == {}


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_tier1_lines_draw_the_caller_answer_link_and_deadline(http_script, fake_redis, answer_format):
    # The Tier-1 link line and deadline line carry the caller's wording.lines members with the
    # channel's own url / instant substituted in (plain replace, never str.format).
    http_script.results.append(_ok_response())
    delivery = make_delivery(
        answer_format=answer_format,
        wording=Wording.model_validate(
            {"lines": {"answer_link": "Tap to reply: {url}", "deadline": "Due by {deadline}"}}
        ),
    )

    await SlackChannel().deliver(delivery)

    text = json.loads(http_script.requests[0].content)["text"]
    assert f"Tap to reply: <{delivery.callback_url}>" in text
    assert f"Due by {slack_instant(delivery.timeout_at, delivery.time_zone)}" in text
    assert "Answer here:" not in text


async def test_tier2_lines_draw_the_caller_reply_options_and_deadline(http_script, fake_redis):
    # Options that fit no button are listed through the caller's options line.
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(
        answer_format="select",
        options=["staging", "p" * 80],
        wording=Wording.model_validate(
            {"lines": {"reply": "Answer in the thread.", "deadline": "Closes {deadline}", "options": "Pick: {options}"}}
        ),
    )

    await SlackChannel().deliver(delivery)

    text = json.loads(http_script.requests[0].content)["text"]
    assert f"Pick: staging, {'p' * 80}" in text
    assert f"Answer in the thread. Closes {slack_instant(delivery.timeout_at, delivery.time_zone)}" in text
    assert "Reply in this thread." not in text


async def test_tier2_default_lines_unchanged_without_wording(http_script, fake_redis):
    # Absent wording.lines, the platform's default reply + deadline line composes as before.
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(answer_format="text")

    await SlackChannel().deliver(delivery)

    text = json.loads(http_script.requests[0].content)["text"]
    assert f"Reply in this thread. Deadline: {slack_instant(delivery.timeout_at, delivery.time_zone)}" in text


def test_channel_advertises_media_and_interactive_notifications():
    # The central notify guard reads these before handing a media / options
    # notification to this channel.
    assert SlackChannel.supports_media_notifications is True
    assert SlackChannel.supports_interactive_notifications is True


async def test_deliver_select_renders_option_buttons(http_script, fake_redis):
    # A select ask renders its options as a Block Kit actions block of buttons (value =
    # the option text, action_id = tai42_select:<index>), and the text above them lists none.
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(answer_format="select", options=["staging", "production"])
    await SlackChannel().deliver(delivery)

    payload = json.loads(http_script.requests[0].content)
    blocks = payload["blocks"]
    assert payload["text"] == _drawn(payload) == f"Deploy to production?\n{_reply_and_deadline(delivery)}"
    actions = blocks[-1]
    assert actions["type"] == "actions"
    assert [e["value"] for e in actions["elements"]] == ["staging", "production"]
    assert [e["action_id"] for e in actions["elements"]] == [
        f"{SELECT_ACTION_PREFIX}0",
        f"{SELECT_ACTION_PREFIX}1",
    ]


async def test_deliver_text_with_suggested_replies_renders_buttons(http_script, fake_redis):
    # A text ask MAY carry suggested replies (contract): they render as the same option
    # buttons, and a tap submits the option text as the free-text answer.
    http_script.results.append(_ok_response(ts="1.1"))
    await SlackChannel().deliver(make_delivery(answer_format="text", options=["yes", "no"]))

    actions = json.loads(http_script.requests[0].content)["blocks"][-1]
    assert [e["value"] for e in actions["elements"]] == ["yes", "no"]


async def test_deliver_media_renders_image_and_link_blocks(http_script, fake_redis):
    http_script.results.append(_ok_response(ts="1.1"))
    media = [
        MediaItem(kind=MediaKind.IMAGE, url="https://cdn.test/a.png", caption="a diagram"),
        MediaItem(kind=MediaKind.LINK, url="https://docs.test/spec", caption="the spec"),
    ]
    await SlackChannel().deliver(make_delivery(media=media))

    blocks = json.loads(http_script.requests[0].content)["blocks"]
    assert blocks[0]["type"] == "section"  # the question
    assert {"type": "image", "image_url": "https://cdn.test/a.png", "alt_text": "a diagram"} in blocks
    assert {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "<https://docs.test/spec|the spec>", "verbatim": True},
    } in blocks


async def test_deliver_data_uri_image_is_refused_before_any_send(http_script, fake_redis):
    media = [MediaItem(kind=MediaKind.IMAGE, url="data:image/png;base64,AAAA", caption=None)]
    with pytest.raises(ChannelInputError, match="not an absolute http"):
        await SlackChannel().deliver(make_delivery(media=media))
    assert http_script.requests == []
    assert fake_redis.store == {}


async def test_deliver_form_posts_blocks_and_stores_record(http_script, fake_redis):
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(answer_format="form", schema=_FORM_SCHEMA)

    await SlackChannel().deliver(delivery)

    (request,) = http_script.requests
    assert str(request.url) == "https://slack.com/api/chat.postMessage"
    payload = json.loads(request.content)
    assert payload["channel"] == TEST_DEFAULT_RECIPIENT
    # A form is answered in its modal, so its message asks for no reply in the thread.
    deadline = slack_instant(delivery.timeout_at, delivery.time_zone)
    assert payload["text"] == _drawn(payload) == f"{delivery.question}\nDeadline: {deadline}"
    (button,) = payload["blocks"][-1]["elements"]
    assert decode_open_value(button["value"]) == (delivery.interaction_id, None)
    question = await get_question(delivery.interaction_id)
    assert question is not None
    assert (question.question, question.schema) == (delivery.question, _FORM_SCHEMA)
    # Where the message stands is the response's, the conversation a refused answer is bridged to.
    assert question.conversation == TEST_DEFAULT_RECIPIENT
    assert question.thread_key == f"{TEST_WORKSPACE_ID}:{TEST_DEFAULT_RECIPIENT}:1.1"
    assert fake_redis.ttls[_FORM_KEY] == seconds_until(delivery.timeout_at)
    # The form path never writes a thread correlation (its answer comes via the modal).
    assert not [key for key in fake_redis.store if key.startswith("channel:slack:corr:")]


async def test_deliver_form_stores_the_per_send_data_and_pages_on_the_record(http_script, fake_redis):
    # The modal is built AT CLICK TIME from the record, so the per-send values/options
    # and the step layout ride the record for the open handler to render.
    http_script.results.append(_ok_response(ts="1.1"))
    schema = {"type": "object", "properties": {"colour": {"type": "string"}, "note": {"type": "string"}}}
    delivery = make_delivery(
        answer_format="form",
        schema=schema,
        data=FormData(values={"note": "hi"}, options={"colour": [FormOption(value="r", label="Red")]}),
        pages=[
            FormPage(title="Pick", elements=[FieldElement(kind="field", name="colour")]),
            FormPage(title="Say", elements=[FieldElement(kind="field", name="note")]),
        ],
    )

    await SlackChannel().deliver(delivery)

    record = json.loads(fake_redis.store[_FORM_KEY])
    assert record["values"] == {"note": "hi"}
    assert record["options"] == {"colour": [{"value": "r", "label": "Red"}]}
    assert record["pages"] == [
        {"title": "Pick", "elements": [{"kind": "field", "name": "colour"}], "kind": "input"},
        {"title": "Say", "elements": [{"kind": "field", "name": "note"}], "kind": "input"},
    ]
    # A static form carries no reaction triggers on the record.
    assert record["reactions"] is None


async def test_deliver_form_stores_wording_and_on_mismatch_on_the_record(http_script, fake_redis):
    # The per-send wording (title/cancel/... chrome) and the digression policy ride the record
    # (the modal is built at click time), so a later open/re-render reads the caller's words off
    # it and the ladder reads the policy.
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(
        answer_format="form",
        schema=_FORM_SCHEMA,
        wording=Wording.model_validate({"form": {"open": "Start", "cancel": "Not now", "title": "Tell us"}}),
        on_mismatch=AnswerMismatchPolicy.BRIDGE,
    )

    await SlackChannel().deliver(delivery)

    record = json.loads(fake_redis.store[_FORM_KEY])
    assert record["wording"]["form"]["cancel"] == "Not now"
    assert record["wording"]["form"]["title"] == "Tell us"
    assert record["on_mismatch"] == "bridge"


async def test_deliver_form_threads_the_option_second_line_onto_the_record(http_script, fake_redis):
    # A per-send option's second line (``description``) rides the record so the modal, built
    # at click time, draws it on the option object.
    http_script.results.append(_ok_response(ts="1.1"))
    schema = {"type": "object", "properties": {"plan": {"type": "string"}}}
    delivery = make_delivery(
        answer_format="form",
        schema=schema,
        data=FormData(options={"plan": [FormOption(value="s", label="Standard", description="2-3 days")]}),
    )

    await SlackChannel().deliver(delivery)

    record = json.loads(fake_redis.store[_FORM_KEY])
    assert record["options"] == {"plan": [{"value": "s", "label": "Standard", "description": "2-3 days"}]}


async def test_deliver_form_draws_the_open_button_from_wording_form_open(http_script, fake_redis):
    http_script.results.append(_ok_response(ts="1.1"))
    delivery = make_delivery(
        answer_format="form", schema=_FORM_SCHEMA, wording=Wording.model_validate({"form": {"open": "Begin"}})
    )

    await SlackChannel().deliver(delivery)

    blocks = json.loads(http_script.requests[0].content)["blocks"]
    (button,) = blocks[-1]["elements"]
    assert button["text"] == {"type": "plain_text", "text": "Begin"}


async def test_deliver_form_open_label_over_75_refused_before_any_io(http_script, fake_redis):
    delivery = make_delivery(
        answer_format="form", schema=_FORM_SCHEMA, wording=Wording.model_validate({"form": {"open": "x" * 76}})
    )
    with pytest.raises(ChannelInputError, match=r"open|75"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_with_a_picture_slack_cannot_load_refused_before_any_io(http_script, fake_redis):
    pages = [
        {
            "title": "P",
            "elements": [
                {"kind": "image", "src": "/api/interactions/media/" + "S" * 43},
                *({"kind": "field", "name": name} for name in _FORM_SCHEMA["properties"]),
            ],
        }
    ]
    delivery = make_delivery(answer_format="form", schema=_FORM_SCHEMA, pages=pages)
    with pytest.raises(ChannelInputError, match="not an absolute http"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_cancel_label_over_24_refused_before_any_io(http_script, fake_redis):
    delivery = make_delivery(
        answer_format="form", schema=_FORM_SCHEMA, wording=Wording.model_validate({"form": {"cancel": "x" * 25}})
    )
    with pytest.raises(ChannelInputError, match=r"cancel|close|24"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_title_over_24_refused_before_any_io(http_script, fake_redis):
    delivery = make_delivery(
        answer_format="form", schema=_FORM_SCHEMA, wording=Wording.model_validate({"form": {"title": "x" * 25}})
    )
    with pytest.raises(ChannelInputError, match=r"title|24"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_page_less_form_submit_over_24_refused_before_any_io(http_script, fake_redis):
    # A page-less form's submit takes wording.form.submit; a caller label over the 24-char modal
    # cap is refused at the compose-and-discard, before any store or send.
    delivery = make_delivery(
        answer_format="form", schema=_FORM_SCHEMA, wording=Wording.model_validate({"form": {"submit": "x" * 25}})
    )
    with pytest.raises(ChannelInputError, match=r"submit|24"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_field_choice_label_over_150_refused_before_any_io(http_script, fake_redis):
    # A field's select placeholder (wording.form.fields[name].choice_label) over Slack's 150-char
    # placeholder cap is refused at the compose-and-discard, before any store or send.
    schema = {"type": "object", "properties": {"colour": {"type": "string", "enum": [f"c{i}" for i in range(6)]}}}
    delivery = make_delivery(
        answer_format="form",
        schema=schema,
        wording=Wording.model_validate({"form": {"fields": {"colour": {"choice_label": "x" * 151}}}}),
    )
    with pytest.raises(ChannelInputError, match=r"placeholder|150"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_unavailable_line_past_its_carriers_cap_refused_before_any_io(http_script, fake_redis):
    # The caller's ``status.unavailable`` rides the open button's value and the modal's
    # private_metadata, so a line past either cap is refused at the send, never at the click.
    delivery = make_delivery(
        answer_format="form",
        schema=_FORM_SCHEMA,
        wording=Wording.model_validate({"status": {"unavailable": "x" * 2990}}),
    )
    with pytest.raises(ChannelInputError):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_select_choice_label_draws_nothing_on_slack(http_script, fake_redis):
    # Slack draws the choices inline (option buttons), so there is no list opener to label:
    # wording.choice.label changes nothing in the posted blocks (documented degrade).
    http_script.results.append(_ok_response(ts="1.1"))
    await SlackChannel().deliver(make_delivery(answer_format="select", options=["a", "b"]))
    without = json.loads(http_script.requests[0].content)["blocks"]

    http_script.requests.clear()
    http_script.results.append(_ok_response(ts="1.2"))
    await SlackChannel().deliver(
        make_delivery(
            answer_format="select",
            options=["a", "b"],
            wording=Wording.model_validate({"choice": {"label": "Pick one"}}),
        )
    )
    with_label = json.loads(http_script.requests[0].content)["blocks"]

    assert with_label == without


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_deliver_tier1_answer_controls_draw_nothing_on_slack(http_script, fake_redis, answer_format):
    # Slack draws a Tier-1 ask as a text link (no button), so wording.answer.open/confirm have no
    # control to label — the posted body is byte-for-byte unchanged (documented degrade).
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    http_script.results.append(_ok_response())
    await SlackChannel().deliver(make_delivery(answer_format=answer_format, timeout_at=deadline))
    without = http_script.requests[0].content

    http_script.requests.clear()
    http_script.results.append(_ok_response())
    await SlackChannel().deliver(
        make_delivery(
            answer_format=answer_format,
            timeout_at=deadline,
            wording=Wording.model_validate({"answer": {"open": "Open", "confirm": "Yes"}}),
        )
    )
    with_controls = http_script.requests[0].content

    assert with_controls == without


async def test_deliver_text_reply_hint_draws_nothing_on_slack(http_script, fake_redis):
    # A text ask has no platform reply-input control on Slack (the human replies in-thread),
    # so wording.answer.reply_hint draws nothing — the posted body is byte-for-byte unchanged.
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    http_script.results.append(_ok_response(ts="1.1"))
    await SlackChannel().deliver(make_delivery(answer_format="text", timeout_at=deadline))
    without = http_script.requests[0].content

    http_script.requests.clear()
    http_script.results.append(_ok_response(ts="1.2"))
    await SlackChannel().deliver(
        make_delivery(
            answer_format="text",
            timeout_at=deadline,
            wording=Wording.model_validate({"answer": {"reply_hint": "Type here"}}),
        )
    )
    with_hint = http_script.requests[0].content

    assert with_hint == without


async def test_deliver_form_unmappable_per_send_option_raises_before_any_io(http_script, fake_redis):
    # A per-send option on a non-string property can never render — refused before any
    # store or send, naming the field, never a fallback plain-text delivery.
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    delivery = make_delivery(
        answer_format="form", schema=schema, data=FormData(values={}, options={"count": [FormOption(value="1")]})
    )
    with pytest.raises(ChannelInputError, match="count"):
        await SlackChannel().deliver(delivery)
    assert _FORM_KEY not in fake_redis.store
    assert http_script.requests == []


async def test_deliver_form_reserves_record_before_send(stub_app, fake_redis):
    # The reservation must exist at the moment chat.postMessage is invoked, so a
    # click that races the send finds a live record.
    seen: dict[str, bool] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["present"] = _FORM_KEY in fake_redis.store
        return httpx.Response(200, json={"ok": True, "ts": "1.1", "channel": TEST_DEFAULT_RECIPIENT})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    stub_app.clients.by_class[HttpxClient] = client
    try:
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=_FORM_SCHEMA))
    finally:
        stub_app.clients.by_class.pop(HttpxClient, None)
        await client.aclose()

    assert seen["present"] is True


async def test_deliver_form_releases_record_on_send_failure(http_script, fake_redis):
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))

    with pytest.raises(ChannelDeliveryError, match="channel_not_found"):
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=_FORM_SCHEMA))

    # Reserve-before-send: a failed post releases the reservation.
    assert fake_redis.store == {}


async def test_deliver_form_unmappable_schema_raises_before_any_io(http_script, fake_redis):
    # A nested object has no control on any channel surface — refused before any IO.
    bad = {"type": "object", "properties": {"blob": {"type": "object"}}}

    with pytest.raises(ChannelInputError, match=r"blob.*unsupported type"):
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=bad))

    assert http_script.requests == []
    assert fake_redis.store == {}


async def test_deliver_form_over_cap_modal_raises_before_any_io(http_script, fake_redis):
    # 100 fields → 1 question section + 100 inputs = 101 blocks > the 100-block
    # modal cap. Delivery composes the full modal the click would build, so an
    # uncompletable form is refused before any send or store — never delivered
    # only to 500 when the button is clicked.
    props = {f"f{i}": {"type": "string"} for i in range(100)}
    over_cap = {"type": "object", "properties": props}

    with pytest.raises(ChannelInputError, match="modal exceeds 100 blocks"):
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=over_cap))

    assert http_script.requests == []
    assert fake_redis.store == {}


async def test_validate_form_schema_hook_mirrors_delivery_refusal(http_script, fake_redis):
    # 150 enum options exceed Slack's 100 static-select cap. The ask-time hook
    # refuses the schema (ValueError) for the same limit the delivery path refuses
    # (ChannelInputError): one rule, two doors — so a schema Block Kit could never
    # render is rejected before any state is written rather than persisted and
    # failed at delivery.
    schema = {"type": "object", "properties": {"pick": {"type": "string", "enum": [str(i) for i in range(150)]}}}
    channel = SlackChannel()

    with pytest.raises(ValueError, match="options exceed 100"):
        channel.validate_form_schema(schema, "q", ())

    with pytest.raises(ChannelInputError, match="options exceed 100"):
        await channel.deliver(make_delivery(answer_format="form", schema=schema))

    assert http_script.requests == []
    assert fake_redis.store == {}


@pytest.mark.parametrize("answer_format", ["text", "select"])
@pytest.mark.parametrize("media", [None, [_PICTURE]], ids=["no-picture", "picture"])
@pytest.mark.parametrize("options", [["yes", "no"], ["o" * 80]], ids=["buttons", "listed"])
async def test_a_question_draws_how_and_by_when_to_answer(http_script, fake_redis, answer_format, media, options):
    http_script.results.append(_ok_response())
    delivery = make_delivery(answer_format=answer_format, options=options, media=media)

    await SlackChannel().deliver(delivery)

    payload = _payload(http_script)
    listed = [] if options == ["yes", "no"] else [f"Options: {'o' * 80}"]
    whole = "\n".join(["Deploy to production?", *listed, _reply_and_deadline(delivery)])
    assert payload["text"] == _drawn(payload) == whole


async def test_a_plain_question_is_drawn_from_blocks_too(http_script, fake_redis):
    http_script.results.append(_ok_response())
    delivery = make_delivery()

    await SlackChannel().deliver(delivery)

    payload = _payload(http_script)
    assert payload["parse"] == "none"
    assert payload["text"] == _drawn(payload) == f"Deploy to production?\n{_reply_and_deadline(delivery)}"


async def test_a_question_and_its_callers_lines_show_as_typed(http_script, fake_redis):
    http_script.results.append(_ok_response())
    lines = {"options": "R&D <pick>: {options}", "reply": "Reply to <!channel>.", "deadline": "Due <by> {deadline}"}
    delivery = make_delivery(
        answer_format="select",
        options=["List<String> & more " + "x" * 80],
        wording=Wording.model_validate({"lines": lines}),
    ).model_copy(update={"question": "Dana <dana@example.com>, see https://x.y/q?a=1&b=2."})

    await SlackChannel().deliver(delivery)

    assert _drawn(_payload(http_script)).split("\n") == [
        "Dana &lt;dana@example.com&gt;, see <https://x.y/q?a=1&amp;b=2>.",
        "R&amp;D &lt;pick&gt;: List&lt;String&gt; &amp; more " + "x" * 80,
        f"Reply to &lt;!channel&gt;. Due &lt;by&gt; {slack_instant(delivery.timeout_at, delivery.time_zone)}",
    ]


@pytest.mark.parametrize("answer_format", ["confirm", "external"])
async def test_the_answer_address_is_a_link_with_or_without_a_picture(http_script, fake_redis, answer_format):
    for media in (None, [_PICTURE]):
        http_script.results.append(_ok_response())
        delivery = make_delivery(answer_format=answer_format, media=media, callback_url="http://gateway/cb?a=1&b=2")

        await SlackChannel().deliver(delivery)

        deadline = slack_instant(delivery.timeout_at, delivery.time_zone)
        assert _drawn(_payload(http_script)).split("\n") == [
            "Deploy to production?",
            "Answer here: <http://gateway/cb?a=1&amp;b=2>",
            f"Deadline: {deadline}",
        ]


async def test_deliver_form_draws_a_long_question_and_the_callers_deadline_line(http_script, fake_redis):
    http_script.results.append(_ok_response())
    delivery = make_delivery(
        answer_format="form",
        schema=_FORM_SCHEMA,
        wording=Wording.model_validate({"lines": {"deadline": "Closes {deadline}"}}),
    ).model_copy(update={"question": "Terms & more. " * 400})

    await SlackChannel().deliver(delivery)

    sections = [b["text"]["text"] for b in _payload(http_script)["blocks"] if b["type"] == "section"]
    assert len(sections) > 1
    assert all(len(section) <= 3000 for section in sections)
    assert "&amp;amp;" not in "".join(sections)
    assert sections[-1].endswith(f"Closes {slack_instant(delivery.timeout_at, delivery.time_zone)}")


async def test_a_question_goes_out_as_the_bot_its_sender_identity_names(http_script, fake_redis, connectors):
    connectors.connections["second"] = make_connection("second", "T0SECOND", "U0SECOND", "xoxb-second")
    http_script.results.append(_ok_response(ts="4.4"))

    outcome = await SlackChannel().deliver(
        make_delivery(recipient="C0ANY").model_copy(update={"sender_identity": "T0SECOND"})
    )

    assert http_script.requests[0].headers["Authorization"] == "Bearer xoxb-second"
    assert outcome.our_identity == "T0SECOND"
    assert f"channel:slack:corr:T0SECOND:{TEST_DEFAULT_RECIPIENT}:4.4" in fake_redis.store


async def test_a_refused_connection_sends_and_stores_nothing(http_script, fake_redis, connectors):
    connectors.refuse("The connection has stopped working")

    with pytest.raises(ChannelAddressError, match="has stopped working"):
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=_FORM_SCHEMA))

    assert http_script.requests == []
    assert fake_redis.store == {}


async def test_deliver_form_releases_its_record_when_the_refusals_write_fails(http_script, fake_redis, connectors):
    connectors.write_failure = RuntimeError("the store is away")
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "token_revoked"}))

    with pytest.raises(RuntimeError, match="the store is away"):
        await SlackChannel().deliver(make_delivery(answer_format="form", schema=_FORM_SCHEMA))

    assert fake_redis.store == {}


def _settlement(delivery) -> ChannelSettlement:
    return ChannelSettlement(interaction_id=delivery.interaction_id, timeout_at=delivery.timeout_at, end="withdrawn")


async def test_settle_releases_a_thread_question_and_no_other(http_script, fake_redis):
    channel = SlackChannel()
    ended, standing = make_delivery(), make_delivery(interaction_id="int-2")
    for ts, delivery in (("1.1", ended), ("2.2", standing)):
        http_script.results.append(_ok_response(ts=ts))
        await channel.deliver(delivery)

    await channel.settle(_settlement(ended))
    await channel.settle(_settlement(ended))

    prefix = f"channel:slack:corr:{TEST_WORKSPACE_ID}:{TEST_DEFAULT_RECIPIENT}"
    assert set(fake_redis.store) == {f"{prefix}:2.2", "channel:slack:thread-of:int-2"}
    assert len(http_script.requests) == 2  # the sends alone: nothing is called at the vendor


async def test_settle_releases_a_form_question_and_the_views_open_on_it(http_script, fake_redis):
    http_script.results.append(_ok_response())
    channel = SlackChannel()
    delivery = make_delivery(answer_format="form", schema=_FORM_SCHEMA)
    await channel.deliver(delivery)
    question = await get_question(delivery.interaction_id)
    assert question is not None
    await open_view(start_view(question, view_id="V1", workspace_id=TEST_WORKSPACE_ID, time_zone=None))
    assert await get_view("V1") is not None

    await channel.settle(_settlement(delivery))

    assert fake_redis.store == {}


async def test_settle_needs_no_connection(fake_redis, connectors):
    connectors.refuse("The connection has stopped working")

    await SlackChannel().settle(_settlement(make_delivery()))


@pytest.fixture
async def lost_store(stub_app) -> AsyncIterator[None]:
    """A store that cannot be reached."""

    class _Lost:
        def __getattr__(self, name: str) -> Any:
            async def lost(*args: Any, **kwargs: Any) -> None:
                raise RedisConnectionError("the store is away")

            return lost

    stub_app.clients.by_class[RedisClient] = _Lost()
    try:
        yield
    finally:
        stub_app.clients.by_class.pop(RedisClient, None)


@pytest.mark.usefixtures("lost_store")
async def test_settle_on_a_lost_store_is_retryable():
    with pytest.raises(ChannelDeliveryError, match="int-1") as refused:
        await SlackChannel().settle(_settlement(make_delivery()))

    assert refused.value.retryable is True
