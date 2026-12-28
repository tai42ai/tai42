"""The interactivity door: signature auth, the ``block_actions`` modal open, and
the ``view_submission`` forward with its door-status policy. Every request is
signed with the test secret over the raw FORM-ENCODED body (``payload=<json>``),
so the flow always crosses real verification first."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest
from tai42_contract.channels import AnswerForwardError, ChannelDeliveryError, InboundAnswerOutcome
from tai42_contract.interactions import (
    FieldChangedEvent,
    FormReactionError,
    FormShapeError,
    FormShapeKind,
    SubmittedEvent,
)
from tai42_contract.interactions.models import Wording
from tai42_kit.interactions import form_with_times_written

from tai42_channel_slack.blocks import REPLY_ACTION_PREFIX, SELECT_ACTION_PREFIX, encode_reply_value
from tai42_channel_slack.correlation import store_correlation, store_form_record
from tai42_channel_slack.form_blocks import FIELD_ACTION_ID
from tai42_channel_slack.forms import (
    FORM_OPEN_ACTION_ID,
    FORM_SUBMIT_CALLBACK_ID,
    build_modal_view,
    decode_private_metadata,
)
from tai42_channel_slack.inbound.interactive import _MODAL_RETRY_TEXT as _RETRY_TEXT
from tai42_channel_slack.inbound.interactive import _REACTION_FAILURE_TEXT, slack_interactive

from .conftest import (
    TEST_BOT_TOKEN,
    TEST_DEFAULT_RECIPIENT,
    TEST_SIGNING_SECRET,
    body_json,
    make_interactive_body,
    make_request,
    signed_headers,
    signed_interactive_request,
)

pytestmark = pytest.mark.usefixtures("slack_env")

_INTERACTION_ID = "int-77"
_CALLBACK = "http://gateway/api/interactions/callback/ticket-form"
_QUESTION = "Give us your details"
_FORM_KEY = f"channel:slack:form:{_INTERACTION_ID}"
_EXPIRED_TEXT = "This question is no longer available; it has expired."

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "full_name": {"type": "string", "title": "Full name"},
        "count": {"type": "integer"},
    },
    "required": ["full_name"],
}


async def _seed_form(fake_redis, schema: dict[str, Any] | None = None, time_zone: str | None = None) -> None:
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        schema or _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        time_zone=time_zone,
    )


def _block_actions(action_id: str = FORM_OPEN_ACTION_ID, value: Any = _INTERACTION_ID, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "block_actions", "trigger_id": "trg-1", "actions": [{"action_id": action_id}]}
    if value is not None:
        payload["actions"][0]["value"] = value
    payload.update(extra)
    return payload


def _default_state() -> dict[str, Any]:
    return {
        "full_name": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "Alice"}},
        "count": {FIELD_ACTION_ID: {"type": "number_input", "value": "3"}},
    }


def _view_submission(state: dict[str, Any] | None = None, **view_overrides: Any) -> dict[str, Any]:
    view: dict[str, Any] = {
        "callback_id": FORM_SUBMIT_CALLBACK_ID,
        "private_metadata": json.dumps({"id": _INTERACTION_ID}),
        "state": {"values": state if state is not None else _default_state()},
    }
    view.update(view_overrides)
    return {"type": "view_submission", "view": view}


# -- transport auth -----------------------------------------------------------


async def test_unsigned_request_is_401(fake_redis):
    response = await slack_interactive(make_request(make_interactive_body(_block_actions()), {}))
    assert response.status_code == 401
    assert body_json(response) == {"error": "signature verification failed"}


async def test_unset_signing_secret_is_500(no_slack_env):
    response = await slack_interactive(signed_interactive_request(_block_actions()))
    assert response.status_code == 500
    assert body_json(response) == {"error": "channel misconfigured"}


async def test_oversized_body_is_413():
    response = await slack_interactive(make_request(b"x" * (1 * 1024 * 1024 + 1), {}))
    assert response.status_code == 413


async def test_body_without_payload_field_is_400():
    body = b"nothing=here"
    response = await slack_interactive(make_request(body, signed_headers(body, TEST_SIGNING_SECRET)))
    assert response.status_code == 400
    assert body_json(response) == {"error": "body must carry a JSON payload field"}


async def test_unknown_payload_type_is_acked_ignored():
    response = await slack_interactive(signed_interactive_request({"type": "shortcut"}))
    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}


# -- option-button taps (select / suggested-reply / notify options) -----------


def _select_tap(
    index: int = 1,
    value: Any = "blue",
    message_ts: str = "123.456",
    channel_id: str = TEST_DEFAULT_RECIPIENT,
    action_ts: str = "1700.1",
) -> dict[str, Any]:
    action: dict[str, Any] = {"action_id": f"{SELECT_ACTION_PREFIX}{index}", "type": "button", "action_ts": action_ts}
    if value is not None:
        action["value"] = value
    return {
        "type": "block_actions",
        "user": {"id": "U0PARTICIPANT"},
        "container": {"type": "message", "message_ts": message_ts, "channel_id": channel_id},
        "channel": {"id": channel_id, "name": "chan"},
        "actions": [action],
    }


async def test_select_button_tap_resolves_via_ladder(fake_redis, channels, stub_conversations):
    # A tap on a select option button resolves through the ladder with the anchor
    # message ts as the correlation key and the button value as the answer.
    await store_correlation("123.456", _CALLBACK, "int-1", datetime.now(UTC) + timedelta(minutes=10))
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await slack_interactive(signed_interactive_request(_select_tap(index=1, value="blue")))

    assert response.status_code == 200
    assert body_json(response) == {"status": "forwarded"}
    assert len(channels.inbound_calls) == 1
    call = channels.inbound_calls[0]
    assert call.correlation_key == "123.456"
    assert call.answer == "blue"
    assert call.bridge.provider_message_id == "1700.1"  # the tap's action_ts
    assert call.bridge.medium_message_id is None  # a tap is no message of the participant's own


async def test_notify_option_tap_bridges_on_correlation_miss(fake_redis, channels, stub_conversations):
    # A notify-option tap has no pending ask: the thread peek misses, so the option
    # text enters the conversation as a visitor message (no ladder call).
    response = await slack_interactive(signed_interactive_request(_select_tap(index=0, value="apples")))

    assert response.status_code == 200
    assert body_json(response) == {"status": "accepted"}
    assert channels.inbound_calls == []
    assert len(stub_conversations.accept_calls) == 1
    call = stub_conversations.accept_calls[0]
    assert call["text"] == "apples"
    assert call["client_address"] == TEST_DEFAULT_RECIPIENT


async def test_tap_from_non_allowlisted_channel_bridges_without_resolving(fake_redis, channels, stub_conversations):
    # A live ask is anchored on this ts, but the tap arrives from a channel OUTSIDE the
    # allowlist. Mirroring the typed-reply path's gate (_process_event), the tap never
    # reaches the answer ladder — it bridges directly, so a tap from a non-allowlisted
    # channel can never resolve a pending ask, exactly as a typed message would not.
    await store_correlation("123.456", _CALLBACK, "int-1", datetime.now(UTC) + timedelta(minutes=10))
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await slack_interactive(
        signed_interactive_request(_select_tap(index=1, value="blue", channel_id="C0OUTSIDE"))
    )

    assert response.status_code == 200
    assert body_json(response) == {"status": "accepted"}
    assert channels.inbound_calls == []  # the ladder was never consulted
    assert len(stub_conversations.accept_calls) == 1
    call = stub_conversations.accept_calls[0]
    assert call["text"] == "blue"
    assert call["client_address"] == "C0OUTSIDE"


def _reply_tap(
    index: int = 0,
    text: str = "apples",
    option_id: str | None = None,
    message_ts: str = "123.456",
    channel_id: str = TEST_DEFAULT_RECIPIENT,
    action_ts: str = "1700.1",
) -> dict[str, Any]:
    action: dict[str, Any] = {
        "action_id": f"{REPLY_ACTION_PREFIX}{index}",
        "type": "button",
        "action_ts": action_ts,
        "value": encode_reply_value(text, option_id),
    }
    return {
        "type": "block_actions",
        "user": {"id": "U0PARTICIPANT"},
        "container": {"type": "message", "message_ts": message_ts, "channel_id": channel_id},
        "channel": {"id": channel_id, "name": "chan"},
        "actions": [action],
    }


async def test_reply_option_tap_bridges_with_reply_id_param(fake_redis, channels, stub_conversations):
    # A notify reply-option tap carries the submit text plus the author-set id in its value
    # envelope. With no pending ask it bridges: the text is the turn, and the id rides as
    # params.reply_id (the channel-agnostic tap enrichment a consumer reads).
    response = await slack_interactive(signed_interactive_request(_reply_tap(text="Retry it", option_id="opt-retry")))

    assert response.status_code == 200
    assert body_json(response) == {"status": "accepted"}
    assert channels.inbound_calls == []
    (call,) = stub_conversations.accept_calls
    assert call["text"] == "Retry it"
    assert call["params"] == {"reply_id": "opt-retry"}


async def test_reply_option_tap_without_id_bridges_without_params(fake_redis, channels, stub_conversations):
    # A reply option with no author-set id bridges the text with no enrichment params.
    response = await slack_interactive(signed_interactive_request(_reply_tap(text="Just this", option_id=None)))

    assert body_json(response) == {"status": "accepted"}
    (call,) = stub_conversations.accept_calls
    assert call["text"] == "Just this"
    assert call["params"] is None


async def test_reply_option_tap_forwards_reply_id_on_the_answer_path(fake_redis, channels, stub_conversations):
    # A reply-option tap that lands on a live ask resolves through the ladder; the author-set
    # id rides the InboundBridge.params the ladder threads to the callback and the turn.
    await store_correlation("123.456", _CALLBACK, "int-1", datetime.now(UTC) + timedelta(minutes=10))
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = await slack_interactive(signed_interactive_request(_reply_tap(text="Yes", option_id="opt-yes")))

    assert body_json(response) == {"status": "forwarded"}
    (call,) = channels.inbound_calls
    assert call.answer == "Yes"
    assert call.bridge.params == {"reply_id": "opt-yes"}


async def test_link_option_tap_is_acked_ignored(fake_redis, channels, stub_conversations):
    # A link (url) button tap opens the url and submits nothing, so the door acks and ignores
    # it — never a bridged turn, never an answer.
    tap = _reply_tap()
    tap["actions"][0]["action_id"] = "tai42_link:0"
    tap["actions"][0]["url"] = "https://app.test/dash"
    response = await slack_interactive(signed_interactive_request(tap))

    assert body_json(response) == {"status": "ignored"}
    assert channels.inbound_calls == []
    assert stub_conversations.accept_calls == []


async def test_select_tap_without_value_is_acked_ignored(fake_redis, channels, stub_conversations):
    response = await slack_interactive(signed_interactive_request(_select_tap(value=None)))
    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert channels.inbound_calls == []
    assert stub_conversations.accept_calls == []


async def test_select_tap_without_anchor_ts_is_acked_ignored(fake_redis, channels, stub_conversations):
    payload = _select_tap()
    payload["container"] = {"type": "message"}  # no message_ts
    response = await slack_interactive(signed_interactive_request(payload))
    assert response.status_code == 200
    assert body_json(response) == {"status": "ignored"}
    assert channels.inbound_calls == []


async def test_non_utf8_body_is_400():
    body = b"\x80\x81\x82"
    response = await slack_interactive(make_request(body, signed_headers(body, TEST_SIGNING_SECRET)))
    assert response.status_code == 400


async def test_payload_field_not_json_is_400():
    body = urlencode({"payload": "not-json"}).encode()
    response = await slack_interactive(make_request(body, signed_headers(body, TEST_SIGNING_SECRET)))
    assert response.status_code == 400


# -- block_actions ------------------------------------------------------------


async def test_block_actions_opens_modal_with_exact_payload(fake_redis, http_script):
    await _seed_form(fake_redis)
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    response = await slack_interactive(signed_interactive_request(_block_actions()))

    assert body_json(response) == {"status": "opened"}
    (req,) = http_script.requests
    assert str(req.url) == "https://slack.com/api/views.open"
    assert req.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    assert json.loads(req.content) == {
        "trigger_id": "trg-1",
        "view": build_modal_view(_INTERACTION_ID, _QUESTION, _SCHEMA),
    }


async def test_block_actions_modal_carries_the_reserved_per_send_data_and_pages(fake_redis, http_script):
    # The modal is built AT CLICK TIME from the reserved record, so the per-send
    # values/options and step layout reach the opened view.
    schema = {
        "type": "object",
        "properties": {"full_name": {"type": "string", "title": "Full name"}, "tier": {"type": "string"}},
    }
    data = {"values": {"full_name": "Ada"}, "options": {"tier": [{"value": "g", "label": "Gold"}]}}
    pages = [
        {"title": "You", "elements": [{"kind": "field", "name": "full_name"}]},
        {"title": "Plan", "elements": [{"kind": "field", "name": "tier"}]},
    ]
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        schema,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        data=data,
        pages=pages,
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await slack_interactive(signed_interactive_request(_block_actions()))

    (req,) = http_script.requests
    view = json.loads(req.content)["view"]
    assert view == build_modal_view(_INTERACTION_ID, _QUESTION, schema, data["values"], data["options"], pages)
    # A concrete assertion the built view reflects the enrichment: the prefill, the
    # per-send select, and the page headers are all present.
    by_id = {b.get("block_id"): b for b in view["blocks"] if b["type"] == "input"}
    assert by_id["full_name"]["element"]["initial_value"] == "Ada"
    assert by_id["tier"]["element"]["options"] == [{"text": {"type": "plain_text", "text": "Gold"}, "value": "g"}]
    assert [b["text"]["text"] for b in view["blocks"] if b["type"] == "header"] == ["You", "Plan"]


async def test_block_actions_modal_carries_the_number_bounds_slack_checks_inside_the_modal(fake_redis, http_script):
    # A number's inclusive bounds ride the opened modal's number input, so Slack refuses an
    # out-of-range value inside the modal before the submission reaches the answer door.
    schema = {
        "type": "object",
        "properties": {"qty": {"type": "integer", "title": "Quantity", "minimum": 1, "maximum": 9}},
    }
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, datetime.now(UTC) + timedelta(minutes=10))
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await slack_interactive(signed_interactive_request(_block_actions()))

    (req,) = http_script.requests
    view = json.loads(req.content)["view"]
    (block,) = [b for b in view["blocks"] if b["type"] == "input"]
    assert block["element"] == {
        "type": "number_input",
        "action_id": FIELD_ACTION_ID,
        "is_decimal_allowed": False,
        "min_value": "1",
        "max_value": "9",
    }


async def test_block_actions_open_reads_cancel_and_title_off_the_record(fake_redis, http_script):
    # The modal is built AT CLICK TIME from the record, so the caller's cancel label and form
    # title must reach the opened view — a fall back to the platform defaults would be the bug.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        wording=Wording.model_validate({"form": {"open": "Start", "cancel": "Not now", "title": "Tell us"}}),
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await slack_interactive(signed_interactive_request(_block_actions()))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["close"] == {"type": "plain_text", "text": "Not now"}
    assert view["title"] == {"type": "plain_text", "text": "Tell us"}


async def test_block_actions_open_reads_page_less_submit_off_the_record(fake_redis, http_script):
    # A page-less form's modal submit takes the caller's wording.form.submit, read off the record
    # at click time — never the platform default when one was set.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        wording=Wording.model_validate({"form": {"submit": "Send it"}}),
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await slack_interactive(signed_interactive_request(_block_actions()))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["submit"] == {"type": "plain_text", "text": "Send it"}


async def test_block_actions_missing_record_acks_without_opening(fake_redis, http_script):
    # The button outlived its question (record expired) — nothing to open.
    response = await slack_interactive(signed_interactive_request(_block_actions()))

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []


async def test_block_actions_unknown_action_is_ignored(fake_redis, http_script):
    await _seed_form(fake_redis)

    response = await slack_interactive(signed_interactive_request(_block_actions(action_id="some_other_button")))

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []


async def test_block_actions_without_value_raises(fake_redis):
    with pytest.raises(ValueError, match="interaction id"):
        await slack_interactive(signed_interactive_request(_block_actions(value=None)))


async def test_block_actions_without_trigger_id_raises(fake_redis):
    await _seed_form(fake_redis)
    payload = _block_actions()
    del payload["trigger_id"]

    with pytest.raises(ValueError, match="trigger_id"):
        await slack_interactive(signed_interactive_request(payload))


async def test_failed_views_open_surfaces_loudly(fake_redis, http_script):
    await _seed_form(fake_redis)
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "expired_trigger_id"}))

    with pytest.raises(ChannelDeliveryError, match="expired_trigger_id"):
        await slack_interactive(signed_interactive_request(_block_actions()))


async def test_failed_views_open_surfaces_every_documented_field(fake_redis, http_script):
    # views.open routes its ok:false body through the SAME _error_detail helper as
    # chat.postMessage: every documented field kept in Slack's fixed order.
    await _seed_form(fake_redis)
    body = {
        "ok": False,
        "error": "invalid_arguments",
        "warning": "missing_charset",
        "needed": "chat:write",
        "provided": "chat:read",
        "response_metadata": {"messages": ["[ERROR] invalid view"]},
    }
    http_script.results.append(httpx.Response(200, json=body))

    with pytest.raises(ChannelDeliveryError) as excinfo:
        await slack_interactive(signed_interactive_request(_block_actions()))

    assert (
        "views.open failed: error='invalid_arguments' warning='missing_charset' "
        "needed='chat:write' provided='chat:read' "
        'response_metadata={"messages":["[ERROR] invalid view"]}'
    ) in str(excinfo.value)


# -- view_submission ----------------------------------------------------------


async def test_view_submission_forwards_coerced_answer_and_closes(fake_redis, channels):
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert response.status_code == 200
    assert body_json(response) == {}  # empty body closes the modal
    (call,) = channels.inbound_calls
    assert call.correlation_key == _INTERACTION_ID
    assert call.answer == {"full_name": "Alice", "count": 3}  # coerced per the schema
    # A completed modal has no re-reply surface — the channel owns the retry notice.
    assert call.bridge.owns_retry_notice is True
    assert call.bridge.medium_message_id is None  # a modal submission is no message on the medium
    assert _FORM_KEY not in fake_redis.store  # released by the ladder (mirrored)


@pytest.mark.parametrize(
    ("input_mode", "element_type", "submitted"),
    [
        ("email", "email_text_input", "alice@example.com"),
        ("url", "url_text_input", "https://example.com"),
    ],
)
async def test_view_submission_forwards_an_email_or_url_text_input_value(
    fake_redis, channels, input_mode, element_type, submitted
):
    # A string field with inputMode email/url renders its own Slack text element; its submitted
    # value must round-trip through extraction to the answer, not drop out silently.
    schema = {
        "type": "object",
        "properties": {"field": {"type": "string", "inputMode": input_mode}},
        "required": ["field"],
    }
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, datetime.now(UTC) + timedelta(minutes=10))
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    state = {"field": {FIELD_ACTION_ID: {"type": element_type, "value": submitted}}}

    response = await slack_interactive(signed_interactive_request(_view_submission(state=state)))

    assert response.status_code == 200
    (call,) = channels.inbound_calls
    assert call.answer == {"field": submitted}


async def test_view_submission_retry_kept_shows_door_reason_keeps_record(fake_redis, channels):
    # RETRY_KEPT: the ladder kept the record and sent NO participant notice (owns_retry_notice
    # =True), so the channel renders its own inline Block-Kit error carrying the DOOR'S
    # specific reason and the modal stays open — one participant surface, no double message.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "full_name is required"

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"full_name": "full_name is required"},  # the door's own message, not generic text
    }
    assert fake_redis.store[_FORM_KEY]  # kept: the human can correct and resubmit


async def test_view_submission_retry_kept_pins_door_named_field_block(fake_redis, channels):
    # The door names the SECOND field with its plain sentence: the sentence pins under its
    # block_id, not the first field's, so the human reads it inside the modal on the failing control.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "Enter a whole number"
    channels.inbound_retry_field = "count"

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"count": "Enter a whole number"},
    }
    assert fake_redis.store[_FORM_KEY]


async def test_view_submission_retry_kept_pins_an_end_time_refusal_under_the_end_time_block(fake_redis, channels):
    # The door refuses a same-day earlier end time on the END's time field: the sentence pins under
    # that timepicker's block.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date", "rangeStart": "start"},
            "start_time": {"type": "string", "format": "time", "timeOf": "start"},
            "end_time": {"type": "string", "format": "time", "timeOf": "end"},
        },
    }
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, datetime.now(UTC) + timedelta(minutes=10))
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "The end time must be on or after the start time"
    channels.inbound_retry_field = "end_time"
    state = {
        "start": {FIELD_ACTION_ID: {"type": "datepicker", "selected_date": "2026-05-01"}},
        "end": {FIELD_ACTION_ID: {"type": "datepicker", "selected_date": "2026-05-01"}},
        "start_time": {FIELD_ACTION_ID: {"type": "timepicker", "selected_time": "10:00"}},
        "end_time": {FIELD_ACTION_ID: {"type": "timepicker", "selected_time": "09:00"}},
    }

    response = await slack_interactive(signed_interactive_request(_view_submission(state=state)))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"end_time": "The end time must be on or after the start time"},
    }


async def test_view_submission_retry_kept_unknown_field_falls_back_to_first(fake_redis, channels):
    # A door ``field`` that is not a declared schema property has no matching block_id:
    # the error pins under the first field.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "bad"
    channels.inbound_retry_field = "not_a_field"

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": "bad"}}


async def test_view_submission_retry_kept_without_reason_uses_generic_text(fake_redis, channels):
    # When the door gave no usable reason, the inline error falls back to generic text
    # under the first field.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = None

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": _RETRY_TEXT}}
    assert fake_redis.store[_FORM_KEY]


async def test_view_submission_retry_kept_draws_caller_rejected_with_reason(fake_redis, channels):
    # The caller's wording.answer.rejected template is the inline error, its {reason} token
    # filled by the door's own reason (plain replace).
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        wording=Wording.model_validate({"answer": {"rejected": "We could not accept that: {reason}"}}),
    )
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "full_name is required"

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"full_name": "We could not accept that: full_name is required"},
    }


async def test_view_submission_retry_kept_caller_rejected_without_reason_token_is_verbatim(fake_redis, channels):
    # A caller template with no {reason} token is sent verbatim; the door's reason is not appended.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        wording=Wording.model_validate({"answer": {"rejected": "Please check your entries."}}),
    )
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "full_name is required"

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": "Please check your entries."}}


async def test_view_submission_retry_kept_caller_rejected_without_door_reason_leaves_the_token_empty(
    fake_redis, channels
):
    # The caller's template with {reason} but no door reason fills the token with nothing: the
    # sentence is the caller's own words, never mixed with the platform's generic line.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        datetime.now(UTC) + timedelta(minutes=10),
        wording=Wording.model_validate({"answer": {"rejected": "Not accepted: {reason}"}}),
    )
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = None

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"full_name": "Not accepted: "},
    }


async def test_view_submission_bridged_shows_expired_drops_record(fake_redis, channels):
    # BRIDGED: the ask is gone (a 404) — the ladder released the record and bridged the
    # submission; the modal shows the expired notice.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": _EXPIRED_TEXT}}
    assert _FORM_KEY not in fake_redis.store  # released by the ladder (mirrored)


async def test_view_submission_bridged_kept_closes_without_expired_notice(fake_redis, channels):
    # BRIDGED_KEPT: a bridge-policy ask KEPT the correlation (still parked) and bridged the
    # submission as a fresh turn — a digression, not the answer. The modal closes with an
    # empty body (the reply was consumed as a turn) and is NEVER told it expired; the parked
    # ask stays answerable.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED_KEPT

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert response.status_code == 200
    assert body_json(response) == {}  # empty body closes the modal — no expired notice
    assert _EXPIRED_TEXT not in json.dumps(body_json(response))
    assert fake_redis.store[_FORM_KEY]  # the ask stays parked (KEPT), still answerable


async def test_view_submission_no_correlation_shows_expired(fake_redis, channels):
    # The record lapsed between the channel's read and the ladder's peek: NO_CORRELATION
    # — the modal shows the expired notice.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": _EXPIRED_TEXT}}


async def test_view_submission_forward_error_raises(fake_redis, channels):
    await _seed_form(fake_redis)
    channels.inbound_error = AnswerForwardError("callback forward failed: HTTP 500 from the interactions door")

    with pytest.raises(AnswerForwardError, match="HTTP 500"):
        await slack_interactive(signed_interactive_request(_view_submission()))

    assert fake_redis.store[_FORM_KEY]  # kept for Slack's implicit resubmit


async def test_view_submission_missing_record_shows_expired(fake_redis, channels):
    # The form record lapsed between opening the modal and submitting it — the channel
    # never reaches the ladder.
    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": _EXPIRED_TEXT}}
    assert channels.inbound_calls == []


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.NO_CORRELATION, InboundAnswerOutcome.BRIDGED])
async def test_view_submission_gone_ask_draws_the_caller_unavailable_line(fake_redis, channels, outcome):
    # The ask is gone while the record is in hand: the caller's ``status.unavailable`` is the line.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        _future(),
        wording=Wording.model_validate({"status": {"unavailable": "This form is closed now."}}),
    )
    channels.inbound_outcome = outcome

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": "This form is closed now."}}


async def test_view_submission_missing_record_draws_the_carried_unavailable_line(fake_redis, channels):
    # The record is gone, so the caller's ``status.unavailable`` comes from the view's own carrier.
    metadata = json.dumps({"id": _INTERACTION_ID, "unavailable": "This form is closed now."})

    response = await slack_interactive(signed_interactive_request(_view_submission(private_metadata=metadata)))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": "This form is closed now."}}
    assert channels.inbound_calls == []


async def test_block_actions_open_carries_the_record_unavailable_line(fake_redis, http_script):
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        _future(),
        wording=Wording.model_validate({"status": {"unavailable": "This form is closed now."}}),
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))

    await slack_interactive(signed_interactive_request(_block_actions()))

    view = json.loads(http_script.requests[0].content)["view"]
    assert decode_private_metadata(view["private_metadata"]).unavailable == "This form is closed now."


async def test_field_change_re_render_carries_the_record_unavailable_line(fake_redis, http_script, interactions):
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _COND_SCHEMA,
        _QUESTION,
        _future(),
        wording=Wording.model_validate({"status": {"unavailable": "This form is closed now."}}),
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"kind": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "b"}}}}

    await slack_interactive(signed_interactive_request(_field_action("kind", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert decode_private_metadata(view["private_metadata"]).unavailable == "This form is closed now."


async def test_view_submission_missing_record_and_empty_state_raises(fake_redis):
    # No record and no input block to pin the error on: malformed, raised loudly.
    with pytest.raises(ValueError, match="no input block"):
        await slack_interactive(signed_interactive_request(_view_submission(state={})))


async def test_view_submission_wrong_callback_id_is_ignored(fake_redis, http_script):
    response = await slack_interactive(signed_interactive_request(_view_submission(callback_id="not_ours")))

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []


async def test_view_submission_without_private_metadata_raises(fake_redis):
    with pytest.raises(ValueError, match="private_metadata"):
        await slack_interactive(signed_interactive_request(_view_submission(private_metadata="")))


# -- B/A: a field change re-renders the modal (conditional) or runs a reaction ----------------


def _future() -> datetime:
    """A form deadline ten minutes after the moment the test stores the record."""
    return datetime.now(UTC) + timedelta(minutes=10)


def _field_action(block_id: str, state: dict[str, Any], private_metadata: str | None = None) -> dict[str, Any]:
    """A ``block_actions`` from a modal field change: the changed block, the view's state/id/hash."""
    return {
        "type": "block_actions",
        "actions": [{"action_id": FIELD_ACTION_ID, "block_id": block_id}],
        "view": {
            "id": "V1",
            "hash": "h1",
            "private_metadata": private_metadata
            if private_metadata is not None
            else json.dumps({"id": _INTERACTION_ID}),
            "state": {"values": state},
        },
    }


_COND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["a", "b"]},
        "detail": {"type": "string", "visibleWhen": {"field": "kind", "equals": "a"}},
    },
}


async def test_field_change_re_renders_conditional_without_a_consumer_call(fake_redis, http_script, interactions):
    # Conditional visibility on Slack: the platform re-evaluates visibleWhen HERE and views.update the
    # modal to hide the field — never a call to the consumer's reaction handler.
    await store_form_record(_INTERACTION_ID, _CALLBACK, _COND_SCHEMA, _QUESTION, _future())
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"kind": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "b"}}}}

    response = await slack_interactive(signed_interactive_request(_field_action("kind", state)))

    assert body_json(response) == {"status": "updated"}
    assert interactions.react_calls == []  # platform-evaluated, no consumer reaction
    (req,) = http_script.requests
    assert str(req.url) == "https://slack.com/api/views.update"
    payload = json.loads(req.content)
    assert payload["view_id"] == "V1"
    assert payload["hash"] == "h1"
    ids = [b.get("block_id") for b in payload["view"]["blocks"] if b["type"] == "input"]
    assert "detail" not in ids  # hidden: kind == "b"
    assert "kind" in ids


async def test_field_change_re_render_reads_cancel_and_title_off_the_record(fake_redis, http_script, interactions):
    # Every views.update re-render rebuilds the modal from the record, so the caller's cancel
    # label and title ride each re-render too — a re-render that fell back to the defaults
    # would silently change the modal's chrome mid-form.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _COND_SCHEMA,
        _QUESTION,
        _future(),
        wording=Wording.model_validate({"form": {"cancel": "Not now", "title": "Tell us"}}),
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"kind": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "b"}}}}

    await slack_interactive(signed_interactive_request(_field_action("kind", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["close"] == {"type": "plain_text", "text": "Not now"}
    assert view["title"] == {"type": "plain_text", "text": "Tell us"}


async def test_field_change_failed_views_update_surfaces_loudly(fake_redis, http_script, interactions):
    await store_form_record(_INTERACTION_ID, _CALLBACK, _COND_SCHEMA, _QUESTION, _future())
    http_script.results.append(httpx.Response(200, json={"ok": False, "error": "not_found"}))
    state = {"kind": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "b"}}}}

    with pytest.raises(ChannelDeliveryError, match="not_found"):
        await slack_interactive(signed_interactive_request(_field_action("kind", state)))


async def test_field_change_runs_reaction_and_applies_the_update(fake_redis, http_script, interactions):
    # A field_changed reaction runs through the ONE chokepoint and its update is
    # applied by views.update — values set, option lists replaced, display slots filled, errors shown.
    schema = {
        "type": "object",
        "properties": {"qty": {"type": "integer"}, "plan": {"type": "string", "enum": ["basic"]}},
    }
    pages = [
        {
            "title": "Details",
            "elements": [
                {"kind": "body", "slot": "total"},
                {"kind": "field", "name": "qty"},
                {"kind": "field", "name": "plan"},
            ],
            "kind": "input",
        }
    ]
    reactions = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": ["plan"]}
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, _future(), pages=pages, reactions=reactions)
    interactions.react_result = {
        "values": {"qty": 2},
        "options": {"plan": [{"value": "basic", "label": "Basic"}, {"value": "pro", "label": "Pro"}]},
        "errors": {"qty": "check qty"},
        "display": {"total": "Total: 20"},
    }
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    response = await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    assert body_json(response) == {"status": "updated"}
    (call,) = interactions.react_calls
    assert call.interaction_id == _INTERACTION_ID
    assert call.event == FieldChangedEvent(field="qty")
    assert call.partial_values == {"qty": 1}  # the values filled so far, before the update
    view = json.loads(http_script.requests[0].content)["view"]
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert by_id["qty"]["element"]["initial_value"] == "2"  # reaction set value
    assert [o["value"] for o in by_id["plan"]["element"]["options"]] == ["basic", "pro"]  # list replaced
    assert any(b["type"] == "section" and b.get("text", {}).get("text") == "Total: 20" for b in view["blocks"])
    assert any(b["type"] == "context" and "check qty" in b["elements"][0]["text"] for b in view["blocks"])
    # The accumulated reaction state rides private_metadata, surviving the next re-render.
    metadata = decode_private_metadata(view["private_metadata"])
    assert metadata.options["plan"] == [{"value": "basic", "label": "Basic"}, {"value": "pro", "label": "Pro"}]
    assert metadata.display == {"total": "Total: 20"}


async def test_field_change_reaction_clearing_a_field_drops_it_from_the_re_render(
    fake_redis, http_script, interactions
):
    # A ``None`` value clears its field: the re-rendered element carries no initial value and the
    # review page's readback leaves the field out.
    schema = {
        "type": "object",
        "properties": {"qty": {"type": "integer", "title": "Quantity"}, "note": {"type": "string", "title": "Note"}},
    }
    pages = [
        {
            "title": "Details",
            "elements": [{"kind": "field", "name": "qty"}, {"kind": "field", "name": "note"}],
            "kind": "input",
        },
        {"title": "Review", "elements": [], "kind": "review"},
    ]
    reactions = {"field_changed": ["note"], "page_advanced": [], "submitted": False, "choices": []}
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, _future(), pages=pages, reactions=reactions)
    interactions.react_result = {"values": {"qty": None}}
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {
        "qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "4"}},
        "note": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "hi"}},
    }

    response = await slack_interactive(signed_interactive_request(_field_action("note", state)))

    assert body_json(response) == {"status": "updated"}
    view = json.loads(http_script.requests[0].content)["view"]
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert "initial_value" not in by_id["qty"]["element"]
    assert by_id["note"]["element"]["initial_value"] == "hi"
    readback = [b["text"]["text"] for b in view["blocks"] if b["type"] == "section" and "text" in b]
    assert "*Note*: hi" in readback
    assert not any("Quantity" in text for text in readback)


async def _react_with_plan_options(fake_redis, http_script, interactions, plan_options: list[dict[str, Any]]):
    # A ``qty`` change whose reaction replaces the ``plan`` choice list with ``plan_options``.
    schema = {
        "type": "object",
        "properties": {"qty": {"type": "integer"}, "plan": {"type": "string", "enum": ["basic"]}},
    }
    reactions = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": ["plan"]}
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, _future(), reactions=reactions)
    interactions.react_result = {"options": {"plan": plan_options}}
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}
    return await slack_interactive(signed_interactive_request(_field_action("qty", state)))


async def test_field_change_reaction_option_second_line_draws_on_the_re_rendered_option(
    fake_redis, http_script, interactions
):
    # A reaction's replaced option carries its second line (``description``) onto the re-rendered
    # option object, exactly as the first render draws it; a blank description is absent.
    await _react_with_plan_options(
        fake_redis,
        http_script,
        interactions,
        [
            {"value": "s", "label": "Standard", "description": "2-3 days"},
            {"value": "x", "label": "Express", "description": "  "},
        ],
    )

    view = json.loads(http_script.requests[0].content)["view"]
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert by_id["plan"]["element"]["options"] == [
        {
            "text": {"type": "plain_text", "text": "Standard"},
            "value": "s",
            "description": {"type": "plain_text", "text": "2-3 days"},
        },
        {"text": {"type": "plain_text", "text": "Express"}, "value": "x"},
    ]
    # The second line survives the next re-render in the accumulated reaction state.
    assert decode_private_metadata(view["private_metadata"]).options["plan"] == [
        {"value": "s", "label": "Standard", "description": "2-3 days"},
        {"value": "x", "label": "Express"},
    ]


@pytest.mark.parametrize(
    ("option", "message"),
    [
        ({"value": "s", "label": "Standard", "description": "d" * 76}, r"plan.*description exceeds 75"),
        ({"value": "s", "label": "L" * 76}, r"plan.*exceeds 75"),
    ],
    ids=["description", "label"],
)
async def test_field_change_reaction_option_over_the_cap_shows_the_failure_banner(
    fake_redis, http_script, interactions, caplog, option, message
):
    # A reaction whose replaced option (its second line or its label) is past Slack's 75-character
    # option-text cap cannot be drawn: like a failing handler it surfaces LOUDLY — a logged exception
    # and the failure banner on the re-rendered modal, which keeps the pre-reaction choices — never a
    # 500, a truncated option or a stale modal with no notice.
    response = await _react_with_plan_options(fake_redis, http_script, interactions, [option])

    assert body_json(response) == {"status": "updated"}
    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1]["type"] == "section"
    assert view["blocks"][1]["text"]["text"] == _REACTION_FAILURE_TEXT
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert [o["value"] for o in by_id["plan"]["element"]["options"]] == ["basic"]
    assert "plan" not in decode_private_metadata(view["private_metadata"]).options
    logged = [r for r in caplog.records if r.exc_info]
    assert logged
    exc = logged[-1].exc_info
    assert exc is not None
    assert re.search(message, str(exc[1]))


_STALE_PICK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "qty": {"type": "integer"},
        "plan": {"type": "string", "enum": ["basic"]},
        "extras": {"type": "array", "items": {"type": "string", "enum": ["a", "b"]}},
    },
}
_STALE_PICK_REACTIONS: dict[str, Any] = {
    "field_changed": ["qty"],
    "page_advanced": [],
    "submitted": False,
    "choices": ["plan", "extras"],
}
_STALE_PICK_STATE: dict[str, Any] = {
    "qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}},
    "plan": {FIELD_ACTION_ID: {"type": "radio_buttons", "selected_option": {"value": "basic"}}},
    "extras": {FIELD_ACTION_ID: {"type": "checkboxes", "selected_options": [{"value": "a"}, {"value": "b"}]}},
}


async def _react_over_picks(fake_redis, http_script, interactions, react_result: dict[str, Any]) -> dict[str, Any]:
    # A ``qty`` change while ``plan`` is picked and both ``extras`` are checked; returns the re-rendered view.
    await store_form_record(
        _INTERACTION_ID, _CALLBACK, _STALE_PICK_SCHEMA, _QUESTION, _future(), reactions=_STALE_PICK_REACTIONS
    )
    interactions.react_result = react_result
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    response = await slack_interactive(signed_interactive_request(_field_action("qty", _STALE_PICK_STATE)))
    assert body_json(response) == {"status": "updated"}
    return json.loads(http_script.requests[0].content)["view"]


def _no_banner(view: dict[str, Any]) -> bool:
    return not any(b["type"] == "section" and b["text"]["text"] == _REACTION_FAILURE_TEXT for b in view["blocks"])


async def test_field_change_reaction_replacing_a_list_drops_the_pick_it_no_longer_offers(
    fake_redis, http_script, interactions
):
    # A reaction that replaces a choice list drops the entered pick the new list no longer offers:
    # a single choice is cleared, a multiple choice keeps only its offered entries — the modal
    # shows the new lists, never the failure banner over the old ones.
    view = await _react_over_picks(
        fake_redis,
        http_script,
        interactions,
        {
            "options": {
                "plan": [{"value": "pro", "label": "Pro"}, {"value": "max", "label": "Max"}],
                "extras": [{"value": "b"}, {"value": "c"}],
            }
        },
    )

    assert _no_banner(view)
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert [o["value"] for o in by_id["plan"]["element"]["options"]] == ["pro", "max"]
    assert "initial_option" not in by_id["plan"]["element"]
    assert [o["value"] for o in by_id["extras"]["element"]["options"]] == ["b", "c"]
    assert [o["value"] for o in by_id["extras"]["element"]["initial_options"]] == ["b"]


async def test_field_change_reaction_values_lay_over_the_replaced_lists_unfiltered(
    fake_redis, http_script, interactions
):
    # The reaction's own values are laid on after the stale picks are dropped: a value its new
    # list offers is drawn as the pick.
    view = await _react_over_picks(
        fake_redis,
        http_script,
        interactions,
        {
            "values": {"plan": "max", "extras": ["c"]},
            "options": {
                "plan": [{"value": "pro", "label": "Pro"}, {"value": "max", "label": "Max"}],
                "extras": [{"value": "b"}, {"value": "c"}],
            },
        },
    )

    assert _no_banner(view)
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert by_id["plan"]["element"]["initial_option"]["value"] == "max"
    assert [o["value"] for o in by_id["extras"]["element"]["initial_options"]] == ["c"]


async def test_field_change_reaction_value_outside_its_own_list_shows_the_failure_banner(
    fake_redis, http_script, interactions
):
    # A reaction value its own replaced list does not offer is the reaction's bug, never filtered:
    # the loud path — the failure banner over the pre-reaction modal, the entered picks kept.
    view = await _react_over_picks(
        fake_redis,
        http_script,
        interactions,
        {"values": {"plan": "gold"}, "options": {"plan": [{"value": "pro", "label": "Pro"}]}},
    )

    assert view["blocks"][1]["text"]["text"] == _REACTION_FAILURE_TEXT
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert [o["value"] for o in by_id["plan"]["element"]["options"]] == ["basic"]
    assert by_id["plan"]["element"]["initial_option"]["value"] == "basic"


async def test_field_change_reaction_failure_shows_a_banner(fake_redis, http_script, interactions):
    # A handler failure surfaces LOUDLY — a banner notice on the re-rendered modal — never a
    # stale or silent value.
    schema = {"type": "object", "properties": {"qty": {"type": "integer"}}}
    reactions = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": []}
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, _future(), reactions=reactions)
    interactions.react_error = RuntimeError("boom")
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    response = await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    assert body_json(response) == {"status": "updated"}
    assert len(interactions.react_calls) == 1
    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1]["type"] == "section"  # banner right after the question section
    assert "could not be updated" in view["blocks"][1]["text"]["text"]


_QTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"qty": {"type": "integer"}}}
_QTY_REACTIONS: dict[str, Any] = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": []}


@pytest.mark.parametrize(
    ("error", "banner"),
    [
        (FormReactionError("the price list is offline"), "Could not refresh: the price list is offline."),
        (RuntimeError("boom"), "Could not refresh: ."),
    ],
    ids=["reaction-reason", "other-exception"],
)
async def test_field_change_reaction_failure_draws_the_caller_update_failed(
    fake_redis, http_script, interactions, error, banner
):
    # The caller's ``form.update_failed`` is the banner: a FormReactionError fills ``{reason}``
    # with its reason, any other exception fills it with nothing.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _QTY_SCHEMA,
        _QUESTION,
        _future(),
        reactions=_QTY_REACTIONS,
        wording=Wording.model_validate({"form": {"update_failed": "Could not refresh: {reason}."}}),
    )
    interactions.react_error = error
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1] == {"type": "section", "text": {"type": "mrkdwn", "text": banner}}


async def test_field_change_reaction_failure_without_caller_words_keeps_the_default_banner(
    fake_redis, http_script, interactions
):
    await store_form_record(_INTERACTION_ID, _CALLBACK, _QTY_SCHEMA, _QUESTION, _future(), reactions=_QTY_REACTIONS)
    interactions.react_error = FormReactionError("the price list is offline")
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1]["text"]["text"] == _REACTION_FAILURE_TEXT


async def test_field_change_undrawable_update_draws_the_caller_update_failed_with_no_reason(
    fake_redis, http_script, interactions
):
    # An update the modal cannot draw is this channel's own refusal, not the reaction door's
    # reason, so ``{reason}`` is empty.
    schema = {
        "type": "object",
        "properties": {"qty": {"type": "integer"}, "plan": {"type": "string", "enum": ["basic"]}},
    }
    reactions = {"field_changed": ["qty"], "page_advanced": [], "submitted": False, "choices": ["plan"]}
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        schema,
        _QUESTION,
        _future(),
        reactions=reactions,
        wording=Wording.model_validate({"form": {"update_failed": "Could not refresh: {reason}."}}),
    )
    interactions.react_result = {"options": {"plan": [{"value": "s", "label": "L" * 76}]}}
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1]["text"]["text"] == "Could not refresh: ."


async def test_field_change_picture_slack_cannot_load_draws_the_caller_update_failed(
    fake_redis, http_script, interactions
):
    pages = [
        {
            "title": "P",
            "elements": [{"kind": "image", "slot": "chart", "alt": "a chart"}, {"kind": "field", "name": "qty"}],
            "kind": "input",
        }
    ]
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _QTY_SCHEMA,
        _QUESTION,
        _future(),
        pages=pages,
        reactions=_QTY_REACTIONS,
        wording=Wording.model_validate({"form": {"update_failed": "Could not refresh: {reason}."}}),
    )
    interactions.react_result = {"display": {"chart": "/api/interactions/media/" + "S" * 43}}
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    state = {"qty": {FIELD_ACTION_ID: {"type": "number_input", "value": "1"}}}

    await slack_interactive(signed_interactive_request(_field_action("qty", state)))

    view = json.loads(http_script.requests[0].content)["view"]
    assert view["blocks"][1]["text"]["text"] == "Could not refresh: ."
    assert all(block["type"] != "image" for block in view["blocks"])


async def test_field_change_with_no_record_is_ignored(fake_redis, http_script, interactions):
    # The modal outlived its question: nothing to re-render, no reaction run, no update sent.
    state = {"kind": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "x"}}}
    response = await slack_interactive(signed_interactive_request(_field_action("kind", state)))

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []
    assert interactions.react_calls == []


async def test_field_change_on_unstamped_view_is_ignored(fake_redis, http_script, interactions):
    await _seed_form(fake_redis)
    state = {"full_name": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "x"}}}
    response = await slack_interactive(
        signed_interactive_request(_field_action("full_name", state, private_metadata="not-json"))
    )

    assert body_json(response) == {"status": "ignored"}
    assert http_script.requests == []


# -- A: the submitted reaction is the consumer's final check on view_submission ---------------


async def _seed_reacting_submit(fake_redis) -> None:
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    await store_form_record(_INTERACTION_ID, _CALLBACK, _SCHEMA, _QUESTION, _future(), reactions=reactions)


async def test_view_submission_date_bound_violation_degrades_to_an_inline_error(fake_redis, channels):
    # Date-bound degrade on Slack: the date picker draws no bound, so an out-of-range date
    # reaches submit, the one answer check rejects it (AnswerMismatchError field="on"), and the
    # ladder's RETRY_KEPT carries that field — the door pins it as a response_action:errors on
    # the date field's own block_id (the modal stays open to correct it).
    schema = {
        "type": "object",
        "properties": {"on": {"type": "string", "format": "date", "minDate": "2026-01-01", "maxDate": "2026-12-31"}},
    }
    await store_form_record(_INTERACTION_ID, _CALLBACK, schema, _QUESTION, _future())
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "Choose a date on or after 2026-01-01"
    channels.inbound_retry_field = "on"
    state = {"on": {FIELD_ACTION_ID: {"type": "datepicker", "selected_date": "2025-06-01"}}}

    response = await slack_interactive(signed_interactive_request(_view_submission(state=state)))

    assert body_json(response) == {
        "response_action": "errors",
        "errors": {"on": "Choose a date on or after 2026-01-01"},
    }
    assert fake_redis.store[_FORM_KEY]  # kept: the human corrects the out-of-range date and resubmits


async def test_view_submission_submitted_reaction_errors_keep_the_modal_open(fake_redis, channels, interactions):
    await _seed_reacting_submit(fake_redis)
    interactions.react_result = {"errors": {"full_name": "not allowed"}}

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": "not allowed"}}
    (call,) = interactions.react_calls
    assert call.event == SubmittedEvent()
    assert channels.inbound_calls == []  # the answer was NOT forwarded — the consumer refused it


async def test_view_submission_submitted_reaction_clean_forwards_the_answer(fake_redis, channels, interactions):
    await _seed_reacting_submit(fake_redis)
    interactions.react_result = {}  # the consumer accepts
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {}  # forwarded closes the modal
    (call,) = interactions.react_calls
    assert call.event == SubmittedEvent()
    assert call.partial_values == {"full_name": "Alice", "count": 3}
    (forwarded,) = channels.inbound_calls
    assert forwarded.answer == {"full_name": "Alice", "count": 3}


async def test_view_submission_submitted_reaction_clearing_a_field_forwards_the_answer_without_it(
    fake_redis, channels, interactions
):
    await _seed_reacting_submit(fake_redis)
    interactions.react_result = {"values": {"count": None}}
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {}
    (forwarded,) = channels.inbound_calls
    assert forwarded.answer == {"full_name": "Alice"}


async def test_view_submission_submitted_reaction_finalizes_values(fake_redis, channels, interactions):
    await _seed_reacting_submit(fake_redis)
    interactions.react_result = {"values": {"count": 99}}  # the check normalises a value
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {}
    (forwarded,) = channels.inbound_calls
    assert forwarded.answer["count"] == 99  # the finalized value is what the consumer receives


async def test_view_submission_submitted_reaction_failure_is_a_loud_inline_error(fake_redis, channels, interactions):
    await _seed_reacting_submit(fake_redis)
    interactions.react_error = RuntimeError("boom")

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": _REACTION_FAILURE_TEXT}}
    assert channels.inbound_calls == []  # never silently accepted


@pytest.mark.parametrize(
    ("error", "line"),
    [
        (FormReactionError("the name list is offline"), "Could not check: the name list is offline."),
        (RuntimeError("boom"), "Could not check: ."),
    ],
    ids=["reaction-reason", "other-exception"],
)
async def test_view_submission_submitted_reaction_failure_draws_the_caller_update_failed(
    fake_redis, channels, interactions, error, line
):
    reactions = {"field_changed": [], "page_advanced": [], "submitted": True, "choices": []}
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SCHEMA,
        _QUESTION,
        _future(),
        reactions=reactions,
        wording=Wording.model_validate({"form": {"update_failed": "Could not check: {reason}."}}),
    )
    interactions.react_error = error

    response = await slack_interactive(signed_interactive_request(_view_submission()))

    assert body_json(response) == {"response_action": "errors", "errors": {"full_name": line}}
    assert channels.inbound_calls == []


async def test_view_submission_without_reactions_runs_no_submitted_check(fake_redis, channels, interactions):
    # A static form reaches the ladder directly — the reaction chokepoint is never consulted.
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    await slack_interactive(signed_interactive_request(_view_submission()))

    assert interactions.react_calls == []


# -- a submit reaction that replaces a choice list ---------------------------------------------

_SUBMIT_PICK_SCHEMA: dict[str, Any] = {**_STALE_PICK_SCHEMA, "required": ["plan"]}
_SUBMIT_PICK_REACTIONS: dict[str, Any] = {**_STALE_PICK_REACTIONS, "field_changed": [], "submitted": True}
_NEW_PLAN_LIST: list[dict[str, Any]] = [{"value": "pro", "label": "Pro"}, {"value": "max", "label": "Max"}]


def _judge_required_plan(values: Any) -> list[FormShapeError]:
    # The shape check's verdict on the values it is given: ``plan`` is required.
    if values.get("plan"):
        return []
    return [FormShapeError(field="plan", kind=FormShapeKind.REQUIRED, params={}, message="This field is required.")]


async def _submit_over_picks(fake_redis, interactions, react_result: dict[str, Any], **record: Any) -> dict[str, Any]:
    # A submit while ``plan`` is picked and both ``extras`` are checked; the submit reaction answers ``react_result``.
    await store_form_record(
        _INTERACTION_ID,
        _CALLBACK,
        _SUBMIT_PICK_SCHEMA,
        _QUESTION,
        _future(),
        reactions=_SUBMIT_PICK_REACTIONS,
        **record,
    )
    interactions.react_result = react_result
    interactions.shape_judge = _judge_required_plan
    return body_json(await slack_interactive(signed_interactive_request(_view_submission(state=_STALE_PICK_STATE))))


async def test_view_submission_reaction_replacing_a_list_forwards_without_the_pick_it_no_longer_offers(
    fake_redis, channels, interactions
):
    # The submit reaction replaces both lists and sets ``plan``: the withdrawn ``extras`` pick is
    # dropped (the offered one kept) before the answer is forwarded, exactly as every other channel does.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    body = await _submit_over_picks(
        fake_redis,
        interactions,
        {"values": {"plan": "max"}, "options": {"plan": _NEW_PLAN_LIST, "extras": [{"value": "b"}, {"value": "c"}]}},
    )

    assert body == {}
    (forwarded,) = channels.inbound_calls
    assert forwarded.answer == {"qty": 1, "plan": "max", "extras": ["b"]}
    (shape_call,) = interactions.shape_calls
    assert shape_call.values == {"qty": 1, "plan": "max", "extras": ["b"]}
    assert shape_call.question.format_payload["schema"] == _SUBMIT_PICK_SCHEMA


async def test_view_submission_reaction_dropping_a_required_pick_keeps_the_modal_open_on_the_new_list(
    fake_redis, channels, interactions
):
    # The submit reaction withdraws the held required ``plan`` pick and sets none: the folded answer
    # fails the shape check, so nothing is forwarded and the modal is redrawn (``response_action:
    # update``) with the new list, no pick, and the caller's ``required`` sentence under the field.
    body = await _submit_over_picks(
        fake_redis,
        interactions,
        {"options": {"plan": _NEW_PLAN_LIST}},
        wording={"form": {"fields": {"plan": {"required": "Choose a plan"}}}},
    )

    assert body["response_action"] == "update"
    view = body["view"]
    by_id = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
    assert [o["value"] for o in by_id["plan"]["element"]["options"]] == ["pro", "max"]
    assert "initial_option" not in by_id["plan"]["element"]
    assert [o["value"] for o in by_id["extras"]["element"]["initial_options"]] == ["a", "b"]
    assert any(b["type"] == "context" and "Choose a plan" in b["elements"][0]["text"] for b in view["blocks"])
    assert view["callback_id"] == FORM_SUBMIT_CALLBACK_ID
    assert decode_private_metadata(view["private_metadata"]).options["plan"] == _NEW_PLAN_LIST
    assert channels.inbound_calls == []
    assert fake_redis.store[_FORM_KEY]  # kept: the person picks again and resubmits


async def test_view_submission_reaction_refusal_without_caller_words_shows_the_platform_sentence(
    fake_redis, channels, interactions
):
    body = await _submit_over_picks(fake_redis, interactions, {"options": {"plan": _NEW_PLAN_LIST}})

    assert body["response_action"] == "update"
    assert any(
        b["type"] == "context" and "This field is required." in b["elements"][0]["text"] for b in body["view"]["blocks"]
    )
    assert channels.inbound_calls == []


async def test_view_submission_reaction_without_values_or_lists_runs_no_second_shape_check(
    fake_redis, channels, interactions
):
    # A clean submit reaction that changes nothing forwards the entered answer to the door, which
    # stays the one judge of it.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    body = await _submit_over_picks(fake_redis, interactions, {})

    assert body == {}
    assert interactions.shape_calls == []
    (forwarded,) = channels.inbound_calls
    assert forwarded.answer == {"qty": 1, "plan": "basic", "extras": ["a", "b"]}


_MOMENT_SCHEMA = {"type": "object", "properties": {"at": {"type": "string", "format": "date-time"}}}


def _person(**user: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "user": {"id": "U1", **user}})


async def _opened_zone(fake_redis, http_script, person: Any, asked: str | None) -> str | None:
    """The zone the modal carries once it opened with the scripted ``users.info`` answer."""
    await _seed_form(fake_redis, schema=_MOMENT_SCHEMA, time_zone=asked)
    http_script.results += [person, httpx.Response(200, json={"ok": True})]
    response = await slack_interactive(signed_interactive_request(_block_actions(user={"id": "U1"})))
    assert body_json(response) == {"status": "opened"}
    info, opened = http_script.requests
    assert info.method == "GET"
    assert str(info.url) == "https://slack.com/api/users.info?user=U1"
    assert info.headers["Authorization"] == f"Bearer {TEST_BOT_TOKEN}"
    assert str(opened.url) == "https://slack.com/api/views.open"
    return decode_private_metadata(json.loads(opened.content)["view"]["private_metadata"]).time_zone


@pytest.mark.parametrize(
    ("user", "asked", "zone"),
    [
        ({"tz": "Asia/Tokyo"}, "Asia/Jerusalem", "Asia/Tokyo"),
        ({"tz": "Asia/Tokyo"}, None, "Asia/Tokyo"),
        ({}, "Asia/Jerusalem", "Asia/Jerusalem"),
        ({"tz": None}, "Asia/Jerusalem", "Asia/Jerusalem"),
        ({"tz": ""}, None, None),
    ],
)
async def test_a_form_with_a_date_and_time_opens_in_the_persons_own_zone(
    fake_redis, http_script, user: dict[str, Any], asked: str | None, zone: str | None
):
    assert await _opened_zone(fake_redis, http_script, _person(**user), asked) == zone


async def test_an_app_without_the_users_scope_opens_the_form_and_logs_the_scope_to_approve(
    fake_redis, http_script, caplog
):
    refused = httpx.Response(200, json={"ok": False, "error": "missing_scope", "needed": "users:read"})
    assert await _opened_zone(fake_redis, http_script, refused, "Asia/Jerusalem") == "Asia/Jerusalem"
    assert "'users:read'" in caplog.text


async def _never(*_args: Any, **_kwargs: Any) -> httpx.Response:
    await asyncio.sleep(30)
    raise AssertionError


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            httpx.Response(200, json={"ok": False, "error": "user_not_found"}),
            "users.info failed: error='user_not_found'",
        ),
        (httpx.Response(503), "users.info returned HTTP 503"),
        (httpx.Response(200, text="<html>"), "users.info returned a non-JSON body"),
        (httpx.ConnectError("no route"), "users.info transport failure: no route"),
    ],
)
async def test_any_other_failure_to_read_the_zone_fails_the_opening(fake_redis, http_script, answer, message: str):
    await _seed_form(fake_redis, schema=_MOMENT_SCHEMA, time_zone="Asia/Jerusalem")
    http_script.results.append(answer)
    with pytest.raises(ChannelDeliveryError, match=re.escape(message)):
        await slack_interactive(signed_interactive_request(_block_actions(user={"id": "U1"})))
    assert len(http_script.requests) == 1


async def test_a_zone_that_does_not_come_in_time_fails_the_opening(fake_redis, http_script, monkeypatch):
    monkeypatch.setattr("tai42_channel_slack.client._USER_TIME_ZONE_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(httpx.AsyncClient, "get", _never)
    await _seed_form(fake_redis, schema=_MOMENT_SCHEMA)
    with pytest.raises(ChannelDeliveryError, match=r"users\.info gave no answer within 0\.01 seconds"):
        await slack_interactive(signed_interactive_request(_block_actions(user={"id": "U1"})))


@pytest.mark.parametrize(
    ("zone", "at"), [("Asia/Tokyo", "2026-01-31T16:05:00+09:00"), (None, "2026-01-31T07:05:00+00:00")]
)
async def test_view_submission_forwards_a_picked_date_and_time_in_the_modals_zone(
    fake_redis, channels, zone: str | None, at: str
):
    await _seed_form(fake_redis, schema=_MOMENT_SCHEMA, time_zone="Asia/Jerusalem")
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    state = {"at": {FIELD_ACTION_ID: {"type": "datetimepicker", "selected_date_time": 1769843100}}}
    metadata = {"id": _INTERACTION_ID, **({"time_zone": zone} if zone else {})}

    response = await slack_interactive(
        signed_interactive_request(_view_submission(state=state, private_metadata=json.dumps(metadata)))
    )

    assert response.status_code == 200
    (call,) = channels.inbound_calls
    assert call.answer == {"at": at}


async def test_view_submission_forwards_no_date_and_time_left_unpicked(fake_redis, channels):
    fields = {name: {"type": "string", "format": "date-time"} for name in ("at", "until")}
    schema = {"type": "object", "properties": {**fields, "note": {"type": "string"}}}
    await _seed_form(fake_redis, schema=schema, time_zone="Asia/Jerusalem")
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    entries = {
        "at": {"type": "datetimepicker", "selected_date_time": 1769843100},
        "until": {"type": "datetimepicker", "selected_date_time": None},
        "note": {"type": "plain_text_input", "value": None},
    }
    state = {name: {FIELD_ACTION_ID: entry} for name, entry in entries.items()}
    metadata = json.dumps({"id": _INTERACTION_ID, "time_zone": "Asia/Tokyo"})

    await slack_interactive(signed_interactive_request(_view_submission(state=state, private_metadata=metadata)))

    (call,) = channels.inbound_calls
    assert call.answer == {"at": "2026-01-31T16:05:00+09:00"}


async def test_a_redrawn_modal_keeps_the_persons_zone(fake_redis, http_script):
    schema = {
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time"},
            "why": {"type": "string", "visibleWhen": {"field": "at", "notEmpty": True}},
        },
    }
    pages = [
        {"title": "When", "elements": [{"kind": "field", "name": "at"}, {"kind": "field", "name": "why"}]},
        {"title": "Look", "kind": "review", "elements": []},
    ]
    deadline = datetime.now(UTC) + timedelta(minutes=10)
    await store_form_record(
        _INTERACTION_ID, _CALLBACK, schema, _QUESTION, deadline, pages=pages, time_zone="Asia/Jerusalem"
    )
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    view = {
        "id": "V1",
        "private_metadata": json.dumps({"id": _INTERACTION_ID, "time_zone": "Asia/Tokyo"}),
        "state": {"values": {"at": {FIELD_ACTION_ID: {"type": "datetimepicker", "selected_date_time": 1769843100}}}},
    }
    changed = {
        **_block_actions(FIELD_ACTION_ID, view=view),
        "actions": [{"action_id": FIELD_ACTION_ID, "block_id": "at"}],
    }

    assert body_json(await slack_interactive(signed_interactive_request(changed))) == {"status": "updated"}

    (request,) = http_script.requests
    redrawn = json.loads(request.content)["view"]
    assert decode_private_metadata(redrawn["private_metadata"]).time_zone == "Asia/Tokyo"
    assert "|2026-01-31 16:05 JST>" in json.dumps(redrawn["blocks"])


async def test_view_submission_forwards_no_optional_field_left_empty(fake_redis, channels):
    await _seed_form(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    state = {**_default_state(), "count": {FIELD_ACTION_ID: {"type": "number_input", "value": None}}}

    await slack_interactive(signed_interactive_request(_view_submission(state=state)))

    (call,) = channels.inbound_calls
    assert call.answer == {"full_name": "Alice"}


@pytest.mark.parametrize(
    ("time_format", "listed", "written"),
    [("time", "9:30", "09:30"), ("date-time", "2026-07-01T09:30", "2026-07-01T09:30:00+02:00")],
)
async def test_a_listed_time_is_drawn_in_its_words_and_submitted_in_its_one_spelling(
    fake_redis, http_script, channels, time_format: str, listed: str, written: str
):
    schema = form_with_times_written(
        {
            "type": "object",
            "properties": {
                "at": {"type": "string", "format": time_format, "enum": [listed]},
                "note": {"type": "string", "visibleWhen": {"field": "at", "equals": listed}},
            },
        },
        "Europe/Paris",
    )
    await _seed_form(fake_redis, schema, "Europe/Paris")
    if time_format == "date-time":
        http_script.results.append(httpx.Response(200, json={"ok": True, "user": {"tz": "Europe/Paris"}}))
    http_script.results.append(httpx.Response(200, json={"ok": True}))
    await slack_interactive(signed_interactive_request(_block_actions(user={"id": "U1"})))
    blocks = json.loads(http_script.requests[-1].content)["view"]["blocks"]
    (option,) = next(block["element"]["options"] for block in blocks if block.get("block_id") == "at")
    assert (option["text"]["text"], option["value"]) == (listed, written)

    channels.inbound_outcome = InboundAnswerOutcome.BRIDGED
    state = {
        "at": {FIELD_ACTION_ID: {"type": "static_select", "selected_option": option}},
        "note": {FIELD_ACTION_ID: {"type": "plain_text_input", "value": "x"}},
    }
    await slack_interactive(signed_interactive_request(_view_submission(state=state)))
    (call,) = channels.inbound_calls
    assert call.answer == {"at": written, "note": "x"}
    assert call.bridge.bridge_text == f"at: {written}\nnote: x"
