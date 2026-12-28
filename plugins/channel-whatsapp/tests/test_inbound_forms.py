"""Flow-form replies (``nfm_reply``) — coercion, forward, door-rejection recovery,
and the ask-less ``tai42-nf:`` notify-form namespace."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.channels import AnswerForwardError, ChannelDeliveryError, InboundAnswerOutcome
from tai42_contract.conversations import InboundRejectionReason
from tai42_contract.interactions.models import AnswerWording, FormWording, Wording
from tai42_kit.clients.testing import queued_response
from tai42_kit.interactions import form_with_times_written

import tai42_channel_whatsapp.inbound  # noqa: F401  (route registration side-effect)
from tai42_channel_whatsapp.channel import WhatsAppChannel
from tai42_channel_whatsapp.channel.forms import FLOW_BODY_MAX_CHARS
from tai42_channel_whatsapp.correlation import reserve_pending
from tai42_channel_whatsapp.flows import build_form_flow
from tai42_channel_whatsapp.flows_components import payload_labels
from tai42_channel_whatsapp.flows_date_time import split_schema
from tai42_channel_whatsapp.flows_send_data import build_flow_data
from tai42_channel_whatsapp.inbound.forms import (
    _CALLBACK_REJECTION_OPAQUE,
    _FORM_REJECTION_LEAD,
    _FORM_UNPROCESSABLE,
    _MAX_FORM_REJECTIONS,
    _coerce_form_answer,
    coerce_value,
)

from .conftest import (
    _FORM_QUESTION,
    _FORM_SCHEMA,
    _PENDING_KEY,
    _SEEN_KEY,
    _WAMID,
    PHONE_NUMBER_ID,
    PICTURE_JPEG,
    WA_ID,
    WABA_ID,
    FakeHttpx,
    FakePictureFetch,
    FakeRedis,
    _flow_accepted,
    _flow_cache_key,
    _flow_created,
    _flow_schema_cache_key,
    _pending_intact,
    _published,
    _seed_flow_cache,
    _seed_pending_form,
    _set_stored_rejections,
    expected_flow_name,
    flow_list_page,
    form_reply_payload,
    interactive_payload,
    listed_flow,
    make_delivery,
    message_payload,
    signed_request,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")


# --- Form (Flow) replies: nfm_reply -------------------------------------------


def test_date_value_passes_the_decode_unchanged():
    # Meta's date picker returns a ``YYYY-MM-DD`` string; a ``format: date`` property is a
    # plain string, so the decode leaves it verbatim (no coercion) — the value then satisfies
    # the schema's ``format: date`` at the door.
    prop = {"type": "string", "format": "date"}
    assert coerce_value("2026-09-27", prop) == "2026-09-27"
    assert isinstance(coerce_value("2026-09-27", prop), str)


@pytest.mark.parametrize(("picked", "answer"), [("true", True), ("false", False)])
def test_a_boolean_drawn_as_radio_buttons_is_read_back_from_its_text(picked, answer):
    assert coerce_value(picked, {"type": "boolean", "control": "radio"}) is answer


def test_checkbox_array_value_decodes_as_a_list():
    # A CheckboxGroup (array-of-strings field) returns the list of selected option values;
    # the decode passes it through as the list answer.
    prop = {"type": "array", "items": {"type": "string"}}
    assert coerce_value(["a", "b"], prop) == ["a", "b"]


def test_single_pick_chips_value_unwraps_the_one_element_list_to_the_string():
    # A single-pick ChipsSelector (a string chips choice) returns a one-element list; the decode
    # unwraps it to the string the schema declares.
    prop = {"type": "string", "enum": ["a", "b", "c"], "control": "chips"}
    assert coerce_value(["b"], prop) == "b"


def test_single_pick_chips_value_of_wrong_length_is_forwarded_raw_for_the_door_to_400():
    # A list of any other length cannot be the one string the schema expects, so it is forwarded raw
    # (the door then 400s and restores the pending ask) — never silently collapsed.
    prop = {"type": "string", "enum": ["a", "b", "c"], "control": "chips"}
    assert coerce_value(["a", "b"], prop) == ["a", "b"]
    assert coerce_value([], prop) == []


def test_merged_range_object_splits_onto_the_two_date_keys():
    # A ``rangeStart`` pair drawn as ONE range control returns its value as a ``{start-date,
    # end-date}`` object under the START's payload label; the decode splits it back onto the two
    # scalar schema date keys.
    schema = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date", "title": "From"},
            "end": {"type": "string", "format": "date", "rangeStart": "start", "title": "To"},
        },
        "required": ["start", "end"],
    }
    labels = {label: key for key, label in payload_labels(schema["properties"]).items()}
    response = {"flow_token": "x", "From": {"start-date": "2026-05-01", "end-date": "2026-05-04"}}
    assert _coerce_form_answer(response, schema, labels) == {"start": "2026-05-01", "end": "2026-05-04"}


def _stored_rejections(fake_redis: FakeRedis) -> int:
    """The pending form record's current rejection counter."""
    return json.loads(fake_redis.store[_PENDING_KEY])["rejections"]


async def test_form_reply_forwards_coerced_answer_dict(handler, channels, fake_redis: FakeRedis):
    await _seed_pending_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(
        signed_request(
            form_reply_payload(
                {"flow_token": "int-1", "note": "looks good", "level": "7", "ratio": "3.5", "agree": True}
            )
        )
    )

    assert result.status_code == 200
    # flow_token stripped; level string→int; ratio string→float; agree bool passthrough; note string.
    assert channels.inbound_calls[0].answer == {"note": "looks good", "level": 7, "ratio": 3.5, "agree": True}
    # A form ask owns its retry notice — its correction surface is a re-opened Flow.
    assert channels.inbound_calls[0].bridge.owns_retry_notice is True
    assert not await _pending_intact(fake_redis)  # released by the ladder (mirrored)
    assert _SEEN_KEY in fake_redis.store


async def test_form_reply_coerces_string_boolean(handler, channels, fake_redis: FakeRedis):
    await _seed_pending_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x", "agree": "true"})))

    assert channels.inbound_calls[0].answer == {"note": "x", "agree": True}


async def test_form_reply_bad_coercion_forwards_raw_then_re_sends_flow(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A decimal in an integer field is forwarded raw (int("3.5") fails); the ladder's
    # RETRY_KEPT on this form ask recovers by re-sending a fresh Flow (the channel owns
    # the participant correction here — the ladder sent no notice).
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    # The ladder returns the door's own field-naming reason on RETRY_KEPT.
    channels.inbound_retry_reason = "answer at level: 3.5 is not an integer"
    channels.inbound_retry_field = "level"
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x", "level": "3.5"})))

    assert result.status_code == 200
    assert channels.inbound_calls[0].answer == {"note": "x", "level": "3.5"}  # raw, uncoerced, handed to the ladder
    resend = fake_httpx.calls[0]["json"]  # the ONLY send now — the answer forward is the ladder's
    assert resend["interactive"]["type"] == "flow"
    assert resend["interactive"]["action"]["parameters"]["flow_token"] == "int-1"
    assert resend["interactive"]["action"]["parameters"]["flow_id"] == "flow-cached"
    body = resend["interactive"]["body"]["text"]
    assert _FORM_QUESTION in body  # the question is repeated
    assert "level" in body  # the door's field-naming reason rides the re-sent Flow body (parity restored)
    assert await _pending_intact(fake_redis)  # kept for the re-submission
    assert _stored_rejections(fake_redis) == 1


@pytest.mark.parametrize("raw_number", ["1e999", "nan", "inf"])
async def test_form_reply_non_finite_number_forwarded_raw(
    raw_number: str, waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A value parsing to inf/nan passes jsonschema yet serializes to null downstream;
    # it is forwarded raw so the door 400s and the reply is recovered by a fresh Flow.
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(
        signed_request(form_reply_payload({"flow_token": "int-1", "note": "x", "ratio": raw_number}))
    )

    assert result.status_code == 200
    assert channels.inbound_calls[0].answer == {"note": "x", "ratio": raw_number}  # raw, uncoerced
    assert fake_httpx.calls[0]["json"]["interactive"]["type"] == "flow"  # recovered by a fresh Flow
    assert await _pending_intact(fake_redis)
    assert _stored_rejections(fake_redis) == 1


async def test_form_retry_kept_re_sends_fresh_flow(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # RETRY_KEPT on a form ask recovers by re-sending a fresh Flow for the SAME
    # interaction: same flow_token, the cached flow id, a generic error line, the
    # correlation kept alive with the rejection counted, and a single participant message.
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    assert len(fake_httpx.calls) == 1  # the fresh Flow send only — the answer forward is the ladder's
    assert fake_httpx.calls[0]["url"].endswith(f"/{PHONE_NUMBER_ID}/messages")  # the fresh Flow send
    resend = fake_httpx.calls[0]["json"]
    assert resend["interactive"]["type"] == "flow"
    params = resend["interactive"]["action"]["parameters"]
    assert params["flow_token"] == "int-1"  # same interaction — reply matching unchanged
    assert params["flow_id"] == "flow-cached"  # reuses the cached flow id
    # The door's OWN reason rides the body (restored parity), not a generic line.
    assert resend["interactive"]["body"]["text"] == (
        f"{_FORM_QUESTION}\n\n{_FORM_REJECTION_LEAD} note: must not be blank"
    )
    assert _stored_rejections(fake_redis) == 1  # counter incremented
    assert await _pending_intact(fake_redis)  # pending kept
    assert _SEEN_KEY in fake_redis.store


async def test_form_rejection_resend_reuses_the_same_open_label(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The pending record carries the caller's open-button label, so the door-rejection re-send draws
    # the SAME flow_cta the first send did — a correction message with a different button is the bug.
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=_FORM_SCHEMA,
        question=_FORM_QUESTION,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
        wording=Wording(form=FormWording(open="Start now")),
    )
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    params = fake_httpx.calls[0]["json"]["interactive"]["action"]["parameters"]
    assert params["flow_cta"] == "Start now"


async def test_form_rejection_resend_draws_the_caller_rejected_sentence(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The channel owns the form's retry notice: the re-sent Flow body is the caller's
    # ``wording.answer.rejected`` with the door's own reason substituted for ``{reason}``.
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=_FORM_SCHEMA,
        question=_FORM_QUESTION,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
        wording=Wording(answer=AnswerWording(rejected="We couldn't accept that: {reason}")),
    )
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\nWe couldn't accept that: note: must not be blank"


async def test_form_rejection_resend_draws_caller_rejected_sentence_verbatim_without_token(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A caller sentence with no ``{reason}`` token rides verbatim — the door's reason is not appended.
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=_FORM_SCHEMA,
        question=_FORM_QUESTION,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
        wording=Wording(answer=AnswerWording(rejected="Please check your entries and try again.")),
    )
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\nPlease check your entries and try again."


async def test_form_rejection_resend_reuses_the_submit_and_title(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The re-send reproduces every form word off the stored catalogue: the page-less title and
    # submit label ride the re-built Flow JSON (a cache miss re-creates against the same keyed hash).
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=_FORM_SCHEMA,
        question=_FORM_QUESTION,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
        wording=Wording(form=FormWording(title="Your details", submit="Resend")),
    )
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.get_responses.append(flow_list_page())
    fake_httpx.responses.append(_flow_created("flow-resend"))
    fake_httpx.responses.append(queued_response(200, json={"success": True}))
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    create = fake_httpx.calls[0]["json"]
    screen = json.loads(create["flow_json"])["screens"][0]
    assert screen["title"] == "Your details"
    assert screen["layout"]["children"][-1]["label"] == "Resend"


async def test_form_retry_kept_without_reason_uses_opaque_line(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # When the door gave no usable reason (retry_reason None), the re-sent Flow falls
    # back to the fixed opaque line — the participant is never shown an intermediary's content.
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = None
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\n{_FORM_REJECTION_LEAD} {_CALLBACK_REJECTION_OPAQUE}"


async def test_form_rejection_long_question_drops_question_keeps_error(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A question long enough to overflow Meta's 1024-char interactive.body.text cap is
    # dropped WHOLE from the re-sent Flow body (never a mid-string ellipsis): the fresh
    # Flow re-presents the fields, so the body carries only the bounded lead+error tail
    # — which always fits — and the send succeeds with counter/pending unchanged.
    long_question = "Q" * (FLOW_BODY_MAX_CHARS + 100)
    await _seed_pending_form(question=long_question)
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_REJECTION_LEAD} note: must not be blank"  # tail only — the question is gone
    assert long_question not in body  # no question
    assert not body.startswith("Q")  # not even a chopped prefix of it
    assert "…" not in body  # no ellipsis
    assert "..." not in body
    assert len(body) <= FLOW_BODY_MAX_CHARS  # fits the vendor cap
    assert _stored_rejections(fake_redis) == 1  # counter incremented, same as the short-question path
    assert await _pending_intact(fake_redis)  # pending kept
    assert _SEEN_KEY in fake_redis.store


async def test_form_rejection_body_at_cap_boundary_keeps_question(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The cap is inclusive: a body whose length is EXACTLY the cap keeps the question,
    # and one char more would drop it. Pins the <= boundary against the constant.
    error = "note: must not be blank"
    tail = f"{_FORM_REJECTION_LEAD} {error}"
    question = "Q" * (FLOW_BODY_MAX_CHARS - len(tail) - len("\n\n"))
    await _seed_pending_form(question=question)
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = error
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{question}\n\n{tail}"  # question kept at exactly the cap
    assert len(body) == FLOW_BODY_MAX_CHARS
    assert _stored_rejections(fake_redis) == 1
    assert await _pending_intact(fake_redis)


async def test_form_rejection_cap_stops_re_send_and_bridges(
    waba_env,
    stub_app,
    handler,
    channels,
    fake_redis: FakeRedis,
    fake_httpx: FakeHttpx,
    caplog: pytest.LogCaptureFixture,
):
    # Two RETRY_KEPT rejections under the cap each re-send; the one that reaches the cap
    # does NOT re-send — the participant gets one plain final message, the reservation is
    # released, and a later text bridges normally.
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    _set_stored_rejections(fake_redis, _MAX_FORM_REJECTIONS - 2)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT

    # First rejection: under the cap → re-send, counter +1.
    fake_httpx.responses.append(_flow_accepted("wamid.RS1"))
    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"}, wamid="wamid.R1")))
    assert fake_httpx.calls[-1]["json"]["interactive"]["type"] == "flow"
    assert _stored_rejections(fake_redis) == _MAX_FORM_REJECTIONS - 1

    # Second rejection: still under the cap → second re-send, now at the cap.
    fake_httpx.responses.append(_flow_accepted("wamid.RS2"))
    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"}, wamid="wamid.R2")))
    assert fake_httpx.calls[-1]["json"]["interactive"]["type"] == "flow"
    assert _stored_rejections(fake_redis) == _MAX_FORM_REJECTIONS

    # Third rejection: at the cap → NO flow send, one plain final message, released.
    fake_httpx.responses.append(_flow_accepted("wamid.FINAL"))
    with caplog.at_level("ERROR"):
        result = await handler(
            signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"}, wamid="wamid.R3"))
        )

    assert result.status_code == 200
    final = fake_httpx.calls[-1]["json"]
    assert final["type"] == "text"  # a plain message, never another flow
    assert final["text"]["body"] == _FORM_UNPROCESSABLE
    assert not await _pending_intact(fake_redis)  # released, not re-sent
    assert any(f"cap {_MAX_FORM_REJECTIONS}" in record.message for record in caplog.records)

    # A later inbound text now bridges normally — the pending is gone.
    channels.inbound_outcome = InboundAnswerOutcome.NO_CORRELATION
    await handler(signed_request(message_payload(wamid="wamid.TXT", text="hello")))
    assert len(stub_app.conversations.accept_calls) == 1


async def test_form_rejection_re_send_failure_raises_and_keeps_pending(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A re-send that itself fails (5xx) propagates out of the webhook so Meta
    # redelivers; the pending is kept UNCHANGED (the ladder held it, no bump) and the
    # wamid's claim is released, so the redelivery re-runs the ladder and re-enters.
    await _seed_pending_form()
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    fake_httpx.responses.append(queued_response(500, text="graph down"))  # the re-send itself fails

    with pytest.raises(ChannelDeliveryError, match="HTTP 500"):
        await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert await _pending_intact(fake_redis)  # kept for the redelivery
    assert _stored_rejections(fake_redis) == 0  # a failed re-send does not spend the cap
    assert _SEEN_KEY not in fake_redis.store  # not marked seen — redelivery re-enters


async def test_form_rejection_cache_miss_recreates_flow_and_re_sends(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The published-flow cache is empty at re-send time (the store was lost): the one
    # sender re-creates + re-publishes the Flow from the pending record's inputs and
    # re-sends it — never a stale-lookup raise — and re-caches it under the same key.
    await _seed_pending_form()  # no flow-cache entry seeded
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    fake_httpx.get_responses.append(flow_list_page())
    fake_httpx.responses.append(_flow_created("flow-remade"))
    fake_httpx.responses.append(_published())
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    assert [call["url"] for call in fake_httpx.get_calls] == [f"https://graph.facebook.com/v23.0/{WABA_ID}/flows"]
    assert [call["url"] for call in fake_httpx.calls] == [
        f"https://graph.facebook.com/v23.0/{WABA_ID}/flows",
        "https://graph.facebook.com/v23.0/flow-remade/publish",
        f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages",
    ]
    send = fake_httpx.calls[-1]["json"]
    assert send["interactive"]["type"] == "flow"
    params = send["interactive"]["action"]["parameters"]
    assert params["flow_id"] == "flow-remade"
    assert params["flow_token"] == "int-1"
    assert params["flow_action_payload"]["screen"] == "SCREEN_A"
    assert await _pending_intact(fake_redis)
    assert _stored_rejections(fake_redis) == 1
    assert _SEEN_KEY in fake_redis.store
    # The re-created Flow is now cached under the same key a later hit would reuse.
    _, schema_hash = build_form_flow(_FORM_SCHEMA)
    assert fake_redis.store[_flow_cache_key(schema_hash)] == "flow-remade"


async def test_form_rejection_cache_miss_finds_published_flow_by_name(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The re-send door with the cache lost while the Flow still lives on the WABA: the one
    # sender finds the published Flow by its name, re-sends it and re-caches it — no create.
    await _seed_pending_form()  # no flow-cache entry seeded
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    _, schema_hash = build_form_flow(_FORM_SCHEMA)
    fake_httpx.get_responses.append(
        flow_list_page(listed_flow("flow-live", expected_flow_name(schema_hash), "PUBLISHED"))
    )
    fake_httpx.responses.append(_flow_accepted())

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    assert [call["url"] for call in fake_httpx.get_calls] == [f"https://graph.facebook.com/v23.0/{WABA_ID}/flows"]
    assert [call["url"] for call in fake_httpx.calls] == [
        f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages"
    ]
    assert fake_httpx.calls[0]["json"]["interactive"]["action"]["parameters"]["flow_id"] == "flow-live"
    assert fake_redis.store[_flow_cache_key(schema_hash)] == "flow-live"


async def test_form_deliver_then_rejection_reuses_the_same_flow_through_the_real_key(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The real key path end to end (no hand-seeded cache): a form ask is delivered
    # (create + publish + cache + send), then a door rejection re-sends the SAME Flow —
    # same flow id, entry screen, and per-send data — resolved through the same cache key.
    from tai42_contract.interactions.models import FieldElement, FormData, FormOption, FormPage

    schema = {
        "type": "object",
        "properties": {"tier": {"type": "string", "enum": ["g", "s"]}, "note": {"type": "string"}},
    }
    data = FormData(values={"note": "hi"}, options={"tier": [FormOption(value="g", label="Gold")]})
    pages = [
        FormPage(title="Plan", elements=[FieldElement(kind="field", name="tier")]),
        FormPage(title="Say", elements=[FieldElement(kind="field", name="note")]),
    ]

    # Deliver: cache miss → create + publish + send.
    fake_httpx.get_responses.append(flow_list_page())
    fake_httpx.responses.append(_flow_created("flow-e2e"))
    fake_httpx.responses.append(_published())
    fake_httpx.responses.append(_flow_accepted("wamid.SENT"))
    await WhatsAppChannel().deliver(
        make_delivery(answer_format="form", schema=schema, data=data, pages=pages, question=_FORM_QUESTION)
    )
    first = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]

    # Rejection: cache hit → send only, the SAME Flow reproduced from the pending inputs.
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    fake_httpx.responses.append(_flow_accepted("wamid.RESENT"))
    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    resend = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]
    assert resend["flow_id"] == first["flow_id"] == "flow-e2e"  # same published Flow, no re-create
    assert resend["flow_action_payload"]["screen"] == "SCREEN_A"
    assert resend["flow_action_payload"]["data"] == first["flow_action_payload"]["data"]  # same prefill/options


async def test_form_reply_flow_token_mismatch_bridges_the_values_and_keeps_pending(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The pair's live ask is int-1; the participant sends the form of an earlier ask (int-999),
    # withdrawn since. Its values still reach the conversation as a fresh turn — the readable
    # text, the form, and the token under params — and the live ask is left for its own reply.
    await _seed_pending_form(interaction_id="int-1")
    pending_before = fake_redis.store[_PENDING_KEY]

    result = await handler(
        signed_request(form_reply_payload({"flow_token": "int-999", "Full name": "Alice", "Count": 7}))
    )

    assert result.status_code == 200
    assert not fake_httpx.calls  # nothing forwarded to the door, nothing sent
    assert channels.inbound_calls == []  # the ladder never saw it
    assert fake_redis.store[_PENDING_KEY] == pending_before  # the live ask is untouched
    assert _SEEN_KEY in fake_redis.store
    [turn] = stub_app.conversations.accept_calls
    assert turn["text"] == "Full name: Alice\nCount: 7"
    assert turn["form"] == {"Full name": "Alice", "Count": 7}
    assert turn["params"] == {"flow_token": "int-999"}
    assert turn["provider_message_id"] == _WAMID


async def test_form_reply_without_any_pending_ask_bridges_the_values(
    handler, stub_app, channels, fake_redis: FakeRedis
):
    # No ask is pending on the pair at all (the ask lapsed or was answered): the late form
    # bridges the same way, so the conversation reads what the participant filled in.
    result = await handler(signed_request(form_reply_payload({"flow_token": "int-gone", "note": "late"})))

    assert result.status_code == 200
    assert channels.inbound_calls == []
    assert _PENDING_KEY not in fake_redis.store
    [turn] = stub_app.conversations.accept_calls
    assert turn["text"] == "note: late"
    assert turn["form"] == {"note": "late"}
    assert turn["params"] == {"flow_token": "int-gone"}


async def test_form_reply_without_a_pending_ask_merges_the_referral_params_with_the_token(
    handler, stub_app, fake_redis: FakeRedis
):
    # The message-level entry params (here a click-to-WhatsApp referral) ride on the bridged
    # turn beside the stale token, as on any other bridged message.
    payload = form_reply_payload({"flow_token": "int-gone", "note": "late"})
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["referral"] = {
        "source_url": "https://fb.me/ad/123",
        "source_id": "ad-123",
        "source_type": "ad",
    }

    result = await handler(signed_request(payload))

    assert result.status_code == 200
    [turn] = stub_app.conversations.accept_calls
    assert turn["form"] == {"note": "late"}
    assert turn["params"] == {
        "referral_source_url": "https://fb.me/ad/123",
        "referral_source_id": "ad-123",
        "referral_source_type": "ad",
        "flow_token": "int-gone",
    }


async def test_form_reply_with_a_non_string_flow_token_bridges_the_values_without_the_param(
    handler, stub_app, fake_redis: FakeRedis
):
    # A token that is not a string can name no ask and is no opaque token to carry: the
    # values bridge, params stay empty (None on the turn), and the live ask is untouched.
    await _seed_pending_form(interaction_id="int-1")

    result = await handler(signed_request(form_reply_payload({"flow_token": 42, "note": "x"})))

    assert result.status_code == 200
    assert await _pending_intact(fake_redis)
    [turn] = stub_app.conversations.accept_calls
    assert turn["text"] == "note: x"
    assert turn["form"] == {"note": "x"}
    assert turn["params"] is None


async def test_form_reply_with_only_a_stale_token_bridges_a_non_blank_text(handler, stub_app, fake_redis: FakeRedis):
    # A submitted form with no values beyond its token still bridges a non-blank text
    # (the intake refuses a blank one), with an empty form and the token under params.
    result = await handler(signed_request(form_reply_payload({"flow_token": "int-gone"})))

    assert result.status_code == 200
    [turn] = stub_app.conversations.accept_calls
    assert turn["text"] == "{}"
    assert turn["form"] == {}
    assert turn["params"] == {"flow_token": "int-gone"}


_UNREADABLE_FORM_REPLIES = [
    pytest.param({"type": "nfm_reply", "nfm_reply": "not an object"}, id="nfm-reply-not-an-object"),
    pytest.param({"type": "nfm_reply", "nfm_reply": {"foo": "bar"}}, id="response-json-missing"),
    pytest.param({"type": "nfm_reply", "nfm_reply": {"response_json": 7}}, id="response-json-not-a-string"),
    pytest.param({"type": "nfm_reply", "nfm_reply": {"response_json": "{not json"}}, id="response-json-not-json"),
    pytest.param(
        {"type": "nfm_reply", "nfm_reply": {"response_json": json.dumps(["not", "an", "object"])}},
        id="response-json-not-an-object",
    ),
]


@pytest.mark.parametrize("interactive", _UNREADABLE_FORM_REPLIES)
async def test_an_unreadable_form_reply_gets_one_unreadable_notice(
    interactive, handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A form reply whose response cannot be read carries no values and no text: the user gets
    # one UNREADABLE notice, the warning names the message, the wamid stays claimed, the live
    # ask stays untouched, and nothing is forwarded or bridged.
    await _seed_pending_form()
    payload = interactive_payload(interactive=interactive)

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert stub_app.conversations.rejected_calls == [
        {
            "channel_id": "whatsapp",
            "recipient": WA_ID,
            "sender_identity": PHONE_NUMBER_ID,
            "kind": "form",
            "reason": InboundRejectionReason.UNREADABLE,
            "locale": None,
        }
    ]
    assert not fake_httpx.calls
    assert await _pending_intact(fake_redis)
    assert stub_app.conversations.accept_calls == []
    assert _SEEN_KEY in fake_redis.store
    assert any("response_json" in record.message for record in caplog.records)


@pytest.mark.parametrize("interactive", _UNREADABLE_FORM_REPLIES)
async def test_a_redelivered_unreadable_form_reply_sends_no_second_notice(
    interactive, handler, stub_app, fake_redis: FakeRedis
):
    payload = interactive_payload(interactive=interactive)

    await handler(signed_request(payload))
    await handler(signed_request(payload))

    assert len(stub_app.conversations.rejected_calls) == 1


async def test_form_reply_door_5xx_raises_and_keeps_pending(handler, channels, fake_redis: FakeRedis):
    await _seed_pending_form()
    channels.inbound_error = AnswerForwardError("interactions callback rejected the answer: HTTP 500: oops")

    with pytest.raises(AnswerForwardError, match="HTTP 500"):
        await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert await _pending_intact(fake_redis)  # kept — Meta's retry re-resolves
    assert _SEEN_KEY not in fake_redis.store


# --- Ask-less form (notify) replies: the tai42-nf: token namespace ------------

# Pinned as a LITERAL (not the module constant): this prefix is wire-visible in
# every already-delivered form's token, so changing it orphans those forms.
_NF_PREFIX = "tai42-nf:"


def _nf_token(suffix: str = "cafef00d") -> str:
    _, schema_hash = build_form_flow(_FORM_SCHEMA)
    return f"{_NF_PREFIX}{schema_hash}:{suffix}"


def _seed_schema_cache(fake_redis: FakeRedis, schema: dict[str, Any] = _FORM_SCHEMA) -> str:
    """The durable schema+map entry a notify-form send over ``schema`` left beside the flow id.
    Returns the Flow's schema hash."""
    labels = {label: key for key, label in payload_labels(schema["properties"]).items()}
    _, schema_hash = build_form_flow(schema)
    fake_redis.store[_flow_schema_cache_key(schema_hash)] = json.dumps(
        {"schema": schema, "names": labels, "pages": None, "option_fields": [], "date_bounds": {}}
    )
    return schema_hash


async def test_notify_form_reply_accepts_coerced_form_and_rendered_text(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    _seed_schema_cache(fake_redis)

    result = await handler(
        signed_request(
            form_reply_payload(
                {"flow_token": _nf_token(), "note": "looks good", "level": "7", "ratio": "3.5", "agree": "true"}
            )
        )
    )

    assert result.status_code == 200
    # No pending ask involved: the reply enters the conversation as a participant message,
    # never the inbound-answer ladder.
    assert channels.inbound_calls == []
    assert stub_app.conversations.accept_calls == [
        {
            "channel": "whatsapp",
            "our_identity": PHONE_NUMBER_ID,
            "client_address": WA_ID,
            "cap_key": WA_ID,
            # The rendered label:value lines every consumer sees — the boolean is JSON
            # (``true``), matching the web channel, never Python's ``True`` repr...
            "text": "note: looks good\nlevel: 7\nratio: 3.5\nagree: true",
            "provider_message_id": _WAMID,
            "medium_message_id": _WAMID,
            "reply_to_medium_message_id": None,
            "params": None,
            # ...and the structured copy: flow_token stripped, values coerced to the
            # cached schema's types.
            "form": {"note": "looks good", "level": 7, "ratio": 3.5, "agree": True},
            "attachments": None,
            "location": None,
            # A 3-segment token carries no tag.
            "form_tag": None,
        }
    ]
    assert _SEEN_KEY in fake_redis.store


async def test_notify_form_reply_returns_the_caller_set_form_tag(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    # A 4-segment token (prefix:hash:nonce:tag) hands the caller-set opaque tag back to the
    # bridge beside the form, so the submission round-trips the correlation.
    _seed_schema_cache(fake_redis)
    _, schema_hash = build_form_flow(_FORM_SCHEMA)
    token = f"{_NF_PREFIX}{schema_hash}:cafef00d:ref-42"

    result = await handler(signed_request(form_reply_payload({"flow_token": token, "note": "looks good"})))

    assert result.status_code == 200
    call = stub_app.conversations.accept_calls[0]
    assert call["form"] == {"note": "looks good"}
    assert call["form_tag"] == "ref-42"


async def test_notify_form_reply_cache_miss_degrades_to_raw_values(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    # The schema sidecar is empty (lost store): the reply DEGRADES — raw string values,
    # still accepted — never drops.
    with caplog.at_level(logging.WARNING):
        result = await handler(
            signed_request(form_reply_payload({"flow_token": _nf_token(), "note": "looks good", "level": "7"}))
        )

    assert result.status_code == 200
    call = stub_app.conversations.accept_calls[0]
    assert call["form"] == {"note": "looks good", "level": "7"}  # raw: no schema to coerce against
    assert call["text"] == "note: looks good\nlevel: 7"
    assert _SEEN_KEY in fake_redis.store
    assert any("forwarding raw" in record.getMessage() for record in caplog.records)


async def test_notify_form_reply_unset_waba_id_degrades_to_raw_values(
    handler, stub_app, channels, fake_redis: FakeRedis
):
    # No CHANNEL_WHATSAPP_WABA_ID: the cache cannot even be addressed — same degrade,
    # never a raise that would have Meta redeliver a permanently-failing reply.
    result = await handler(signed_request(form_reply_payload({"flow_token": _nf_token(), "level": "7"})))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls[0]["form"] == {"level": "7"}
    assert _SEEN_KEY in fake_redis.store


async def test_notify_form_reply_leaves_pending_ask_untouched(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    # The masquerade fence: a notify-form reply on a pair with a PENDING ask must not
    # answer, claim, or disturb that ask — the token namespace routes it out before any
    # pending peek.
    await _seed_pending_form()
    _seed_schema_cache(fake_redis)
    pending_before = fake_redis.store[_PENDING_KEY]

    result = await handler(signed_request(form_reply_payload({"flow_token": _nf_token(), "note": "unrelated"})))

    assert result.status_code == 200
    assert channels.inbound_calls == []  # the ladder never saw it
    assert fake_redis.store[_PENDING_KEY] == pending_before  # byte-identical record
    assert stub_app.conversations.accept_calls[0]["form"] == {"note": "unrelated"}

    # The ask is still answerable: a genuine (non-prefixed) form reply resolves it.
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "the answer"}, wamid="wamid.ASK")))
    assert channels.inbound_calls[0].answer == {"note": "the answer"}


async def test_notify_form_reply_redelivery_deduped(waba_env, handler, stub_app, channels, fake_redis: FakeRedis):
    _seed_schema_cache(fake_redis)
    fake_redis.store[_SEEN_KEY] = "done"

    result = await handler(signed_request(form_reply_payload({"flow_token": _nf_token(), "note": "again"})))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []
    assert channels.inbound_calls == []


async def test_notify_form_reply_empty_form_bridges_compact_json(waba_env, handler, stub_app, fake_redis: FakeRedis):
    # A completed form carrying nothing but its token still needs non-blank text for
    # the accept door: the compact-JSON fallback.
    _seed_schema_cache(fake_redis)

    result = await handler(signed_request(form_reply_payload({"flow_token": _nf_token()})))

    assert result.status_code == 200
    call = stub_app.conversations.accept_calls[0]
    assert call["form"] == {}
    assert call["text"] == "{}"
    assert _SEEN_KEY in fake_redis.store


async def test_notify_form_reply_unrouted_logged_and_acked(
    waba_env, handler, stub_app, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    _seed_schema_cache(fake_redis)
    stub_app.conversations.accept_error = LookupError("no route for (whatsapp, ...)")

    with caplog.at_level(logging.WARNING):
        result = await handler(signed_request(form_reply_payload({"flow_token": _nf_token(), "note": "x"})))

    assert result.status_code == 200  # dropped and logged, never a 5xx retry loop
    assert _SEEN_KEY in fake_redis.store
    assert any("unrouted" in record.getMessage() for record in caplog.records)


async def test_non_prefixed_form_reply_takes_the_ask_path_unchanged(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    # A reply whose token is NOT in the notify namespace runs the ask path: pending peek,
    # ladder resolve, no direct bridge accept.
    await _seed_pending_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x", "level": "7"})))

    assert result.status_code == 200
    assert channels.inbound_calls[0].answer == {"note": "x", "level": 7}
    assert stub_app.conversations.accept_calls == []


# --- Odd (non-identifier) property names: payload-label ↔ schema-key mapping ---

# A schema whose property key carries characters Meta's grammar forbids AND whose title
# differs from the key, so the completion-payload label ("Count") is neither the raw key
# nor its identifier-safe component name — the decode must map the label back to the key.
_ODD_SCHEMA = {
    "type": "object",
    "properties": {
        "a.b=/c/4:d": {"type": "integer", "title": "Count"},
        "note": {"type": "string", "title": "Note"},
    },
    "required": [],
}


async def _seed_pending_odd_form(interaction_id: str = "int-1") -> None:
    """A pending form ask whose schema uses a non-identifier property name, with the
    payload-label reverse map the deliver path stores."""
    from datetime import UTC, datetime, timedelta

    labels = {label: key for key, label in payload_labels(_ODD_SCHEMA["properties"]).items()}
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        "https://app.example/api/interactions/callback/ticket-1",
        datetime.now(UTC) + timedelta(minutes=5),
        interaction_id=interaction_id,
        schema=_ODD_SCHEMA,
        question="Q?",
        form_names=labels,
    )


async def test_form_reply_maps_payload_labels_back_to_schema_keys(handler, channels, fake_redis: FakeRedis):
    # Meta relays the completed form keyed by the completion-payload LABELS; the decode maps
    # every key back to the original schema key before coercion.
    await _seed_pending_odd_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    labels = payload_labels(_ODD_SCHEMA["properties"])
    response = {"flow_token": "int-1", labels["a.b=/c/4:d"]: "7", labels["note"]: "hi"}

    result = await handler(signed_request(form_reply_payload(response)))

    assert result.status_code == 200
    # Keyed by the ORIGINAL schema keys, the integer coerced from its Flow string.
    assert channels.inbound_calls[0].answer == {"a.b=/c/4:d": 7, "note": "hi"}


async def test_form_reply_unknown_payload_label_forwarded_under_its_own_key(
    handler, channels, fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
):
    # A response key the map does not know is forwarded under its own key with a warning,
    # never dropped silently.
    await _seed_pending_odd_form()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    labels = payload_labels(_ODD_SCHEMA["properties"])
    response = {"flow_token": "int-1", labels["note"]: "hi", "ghost_field": "x"}

    with caplog.at_level(logging.WARNING):
        result = await handler(signed_request(form_reply_payload(response)))

    assert result.status_code == 200
    assert channels.inbound_calls[0].answer == {"note": "hi", "ghost_field": "x"}
    assert any("unknown payload label" in record.getMessage() for record in caplog.records)


async def test_form_reply_payload_label_equal_to_flow_token_round_trips(handler, channels, fake_redis: FakeRedis):
    # A property titled "flow_token" keys the completion payload "flow_token_2" (the reserved guard
    # keeps it clear of the correlation token Meta injects); the decode maps it back to the schema key
    # while the injected flow_token is stripped, so the field is never lost to the token collision.
    from datetime import UTC, datetime, timedelta

    schema = {
        "type": "object",
        "properties": {"when": {"type": "string", "title": "flow_token"}, "note": {"type": "string"}},
        "required": [],
    }
    plabels = payload_labels(schema["properties"])
    assert plabels["when"] == "flow_token_2"
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        "https://app.example/api/interactions/callback/ticket-1",
        datetime.now(UTC) + timedelta(minutes=5),
        interaction_id="int-1",
        schema=schema,
        question="Q?",
        form_names={label: key for key, label in plabels.items()},
    )
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    response = {"flow_token": "int-1", plabels["when"]: "2026-05-01", plabels["note"]: "hi"}

    result = await handler(signed_request(form_reply_payload(response)))

    assert result.status_code == 200
    assert channels.inbound_calls[0].answer == {"when": "2026-05-01", "note": "hi"}


async def test_notify_form_reply_maps_payload_labels_back_to_schema_keys(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    # The ask-less notify path decodes the same way: the sidecar carries the schema and the
    # reverse map, and the reply's label-keyed answers resolve to schema keys.
    schema_hash = _seed_schema_cache(fake_redis, _ODD_SCHEMA)
    token = f"{_NF_PREFIX}{schema_hash}:cafef00d"
    plabels = payload_labels(_ODD_SCHEMA["properties"])
    response = {"flow_token": token, plabels["a.b=/c/4:d"]: "7", plabels["note"]: "hi"}

    result = await handler(signed_request(form_reply_payload(response)))

    assert result.status_code == 200
    assert channels.inbound_calls == []  # a notify reply is a participant turn, not an answer
    assert stub_app.conversations.accept_calls[0]["form"] == {"a.b=/c/4:d": 7, "note": "hi"}


async def test_form_rejection_resend_names_the_refused_field_by_its_label(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The door refuses with the platform's plain sentence and names the field; the re-sent Flow's
    # body reads "Label: sentence", the label the person saw on the field.
    schema = {
        "type": "object",
        "properties": {"email": {"type": "string", "pattern": "^[^@]+@[^@]+$", "title": "Email address"}},
        "required": ["email"],
    }
    delivery = make_delivery(question=_FORM_QUESTION)
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=schema,
        question=delivery.question,
        form_names={label: key for key, label in payload_labels(schema["properties"]).items()},
    )
    _seed_flow_cache(fake_redis, schema)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "This value is not in the expected form"
    channels.inbound_retry_field = "email"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "Email address": "dhdhdh"})))

    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\n{_FORM_REJECTION_LEAD} Email address: This value is not in the expected form"


# --- the caller's error line, closing sentence and boolean words on the re-send path ------------


async def _reserve_worded(fake_redis: FakeRedis, wording: Wording, pages: list | None = None) -> None:
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        delivery.callback_url,
        delivery.timeout_at,
        interaction_id="int-1",
        schema=_FORM_SCHEMA,
        question=_FORM_QUESTION,
        form_pages=pages,
        form_names={label: key for key, label in payload_labels(_FORM_SCHEMA["properties"]).items()},
        wording=wording,
    )


@pytest.mark.parametrize(
    ("form", "reason", "expected"),
    [
        (None, "note: must not be blank", "Closed. note: must not be blank."),
        (None, None, "Closed. ."),
        (FormWording(error_line="Please check the form"), "note: must not be blank", "Closed. Please check the form."),
        (FormWording(error_line="Please check the form"), None, "Closed. Please check the form."),
    ],
)
async def test_at_the_cap_the_closing_message_is_the_callers_rejected_final(
    waba_env,
    handler,
    channels,
    fake_redis: FakeRedis,
    fake_httpx: FakeHttpx,
    form: FormWording | None,
    reason: str | None,
    expected: str,
):
    wording = Wording(form=form, answer=AnswerWording(rejected_final="Closed. {reason}."))
    await _reserve_worded(fake_redis, wording)
    _set_stored_rejections(fake_redis, _MAX_FORM_REJECTIONS)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = reason
    fake_httpx.responses.append(_flow_accepted("wamid.FINAL"))

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    final = fake_httpx.calls[-1]["json"]
    assert final["type"] == "text"
    assert final["text"]["body"] == expected
    assert not await _pending_intact(fake_redis)


async def test_a_resend_with_a_caller_rejected_and_no_door_reason_leaves_the_token_empty(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await _reserve_worded(fake_redis, Wording(answer=AnswerWording(rejected="Not accepted: [{reason}]")))
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = None
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\nNot accepted: []"
    assert _CALLBACK_REJECTION_OPAQUE not in body


@pytest.mark.parametrize(
    ("answer", "tail"),
    [
        (AnswerWording(rejected="Not accepted: {reason}"), "Not accepted: Please check the form"),
        (None, f"{_FORM_REJECTION_LEAD} Please check the form"),
    ],
)
async def test_a_resend_puts_the_callers_error_line_in_place_of_the_doors_reason(
    waba_env,
    handler,
    channels,
    fake_redis: FakeRedis,
    fake_httpx: FakeHttpx,
    answer: AnswerWording | None,
    tail: str,
):
    await _reserve_worded(fake_redis, Wording(form=FormWording(error_line="Please check the form"), answer=answer))
    _seed_flow_cache(fake_redis)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    body = fake_httpx.calls[0]["json"]["interactive"]["body"]["text"]
    assert body == f"{_FORM_QUESTION}\n\n{tail}"


async def test_a_resend_reproduces_the_first_sends_boolean_words(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    from tai42_contract.interactions.models import FieldWording

    pages = [
        {
            "title": "Ask",
            "elements": [
                {"kind": "field", "name": "note"},
                {"kind": "field", "name": "level"},
                {"kind": "field", "name": "ratio"},
                {"kind": "field", "name": "agree"},
            ],
            "kind": "input",
        },
        {"title": "Check", "elements": [], "kind": "review"},
    ]
    wording = Wording(form=FormWording(fields={"agree": FieldWording(true_label="Si", false_label="Nein")}))
    await _reserve_worded(fake_redis, wording, pages)
    # The Flow the first send published, keyed with the caller's words baked in.
    _seed_flow_cache(fake_redis, pages=pages, boolean_words={"agree": ("Si", "Nein")}, flow_id="flow-worded")
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())

    await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    # The re-send resolves the SAME published Flow from the cache: no lookup, no create.
    assert [call["json"]["type"] for call in fake_httpx.calls] == ["interactive"]
    assert fake_httpx.calls[0]["json"]["interactive"]["action"]["parameters"]["flow_id"] == "flow-worded"


# --- the quoted message's id on a form reply --------------------------------------------------

_QUOTED_FLOW_MESSAGE = "wamid.FLOW"


def _quoting_form_reply(response: dict) -> dict:
    """A completed Flow sent as a reply to the Flow message ``_QUOTED_FLOW_MESSAGE``."""
    payload = form_reply_payload(response)
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["context"] = {"id": _QUOTED_FLOW_MESSAGE}
    return payload


@pytest.mark.parametrize("outcome", [InboundAnswerOutcome.FORWARDED, InboundAnswerOutcome.BRIDGED])
async def test_a_form_reply_answering_its_ask_hands_the_ladder_bridge_the_flow_message_id(
    handler, channels, fake_redis: FakeRedis, outcome
):
    await _seed_pending_form()
    channels.inbound_outcome = outcome

    await handler(signed_request(_quoting_form_reply({"flow_token": "int-1", "note": "x"})))

    (call,) = channels.inbound_calls
    assert call.bridge.reply_to_medium_message_id == _QUOTED_FLOW_MESSAGE


async def test_a_form_reply_for_another_ask_bridges_with_the_flow_message_id(handler, stub_app, fake_redis: FakeRedis):
    await _seed_pending_form(interaction_id="int-1")

    await handler(signed_request(_quoting_form_reply({"flow_token": "int-999", "note": "x"})))

    (call,) = stub_app.conversations.accept_calls
    assert call["reply_to_medium_message_id"] == _QUOTED_FLOW_MESSAGE


async def test_a_notify_form_reply_hands_accept_the_flow_message_id(waba_env, handler, stub_app, fake_redis: FakeRedis):
    _seed_schema_cache(fake_redis)

    await handler(signed_request(_quoting_form_reply({"flow_token": _nf_token(), "note": "x"})))

    (call,) = stub_app.conversations.accept_calls
    assert call["reply_to_medium_message_id"] == _QUOTED_FLOW_MESSAGE
    assert call["params"] is None


async def test_a_correction_re_send_reuses_the_embedded_picture_without_fetching(
    waba_env, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx, picture_fetch: FakePictureFetch
):
    # The pending ask holds the picture already embedded, so a link that died after the first
    # send cannot break the correction: the same Flow, the same data, no second fetch.
    from tai42_contract.interactions.models import DisplayBlock, FieldElement, FormPage
    from tai42_kit.net import MediaFetchError

    link = "https://pics.example/a.jpg"
    pages = [
        FormPage(
            title="Form",
            elements=[
                DisplayBlock(kind="image", src=link),
                DisplayBlock(kind="image", slot="preview", src=link),
                *(FieldElement(kind="field", name=name) for name in _FORM_SCHEMA["properties"]),
            ],
        )
    ]
    delivery = make_delivery(answer_format="form", schema=_FORM_SCHEMA, question=_FORM_QUESTION, pages=pages)
    fake_httpx.get_responses.append(flow_list_page())
    fake_httpx.responses.append(_flow_created("flow-picture"))
    fake_httpx.responses.append(_published())
    fake_httpx.responses.append(_flow_accepted("wamid.FIRST"))
    await WhatsAppChannel().deliver(delivery)
    first = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]

    picture_fetch.faults[link] = MediaFetchError(host="pics.example", status_code=503)
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())
    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    resend = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]
    assert resend["flow_id"] == first["flow_id"] == "flow-picture"
    assert resend["flow_action_payload"] == first["flow_action_payload"]
    assert [url for url, _ in picture_fetch.calls] == [link]


async def test_a_correction_re_send_reuses_the_embedded_stored_picture_without_reading_it(
    waba_env, stub_app, handler, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # The pending ask holds the stored picture already embedded, so a picture that expired after
    # the first send cannot break the correction: the same Flow, the same data, no second read.
    from tai42_contract.interactions import MediaNotFoundError, StoredMedia
    from tai42_contract.interactions.models import DisplayBlock, FieldElement, FormPage

    stored = "/api/interactions/media/" + "S" * 43
    pages = [
        FormPage(
            title="Form",
            elements=[
                DisplayBlock(kind="image", src=stored),
                DisplayBlock(kind="image", slot="preview", src=stored),
                *(FieldElement(kind="field", name=name) for name in _FORM_SCHEMA["properties"]),
            ],
        )
    ]
    stub_app.media.read_result = StoredMedia(mime="image/jpeg", data=PICTURE_JPEG)
    delivery = make_delivery(answer_format="form", schema=_FORM_SCHEMA, question=_FORM_QUESTION, pages=pages)
    fake_httpx.get_responses.append(flow_list_page())
    fake_httpx.responses.append(_flow_created("flow-stored"))
    fake_httpx.responses.append(_published())
    fake_httpx.responses.append(_flow_accepted("wamid.FIRST"))
    await WhatsAppChannel().deliver(delivery)
    first = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]

    stub_app.media.read_error = MediaNotFoundError("stored media not found")
    channels.inbound_outcome = InboundAnswerOutcome.RETRY_KEPT
    channels.inbound_retry_reason = "note: must not be blank"
    fake_httpx.responses.append(_flow_accepted())
    result = await handler(signed_request(form_reply_payload({"flow_token": "int-1", "note": "x"})))

    assert result.status_code == 200
    resend = fake_httpx.calls[-1]["json"]["interactive"]["action"]["parameters"]
    assert resend["flow_id"] == first["flow_id"] == "flow-stored"
    assert resend["flow_action_payload"] == first["flow_action_payload"]
    assert len(stub_app.media.read_calls) == 1


# --- a date and time comes back as one instant --------------------------------------------


_SPLIT_SCHEMA = split_schema(
    {"type": "object", "properties": {"at": {"type": "string", "format": "date-time", "title": "When"}}},
    (),
    "Asia/Jerusalem",
)


def _split_reply(**values: str) -> dict[str, Any]:
    labels = payload_labels(_SPLIT_SCHEMA["properties"])
    return {labels[name]: value for name, value in values.items()}


async def test_an_asks_date_and_time_is_answered_as_the_instant_in_its_zone(handler, channels, fake_redis: FakeRedis):
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        "https://app.example/api/interactions/callback/ticket-1",
        datetime.now(UTC) + timedelta(minutes=5),
        interaction_id="int-1",
        schema=_SPLIT_SCHEMA,
        form_names={label: key for key, label in payload_labels(_SPLIT_SCHEMA["properties"]).items()},
    )
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    reply = {"flow_token": "int-1", **_split_reply(at__date="2026-07-01", at__time="9:30")}
    await handler(signed_request(form_reply_payload(reply)))

    (call,) = channels.inbound_calls
    assert call.answer == {"at": "2026-07-01T09:30:00+03:00"}


@pytest.mark.parametrize(
    ("until", "answer"),
    [
        ({"until__date": "", "until__time": ""}, {"at": "2026-07-01T09:30:00+03:00"}),
        ({"until__date": "2026-07-02", "until__time": ""}, {"at": "2026-07-01T09:30:00+03:00", "until": "2026-07-02"}),
    ],
)
async def test_an_asks_date_and_time_left_empty_is_not_answered_and_a_half_one_is_left_to_the_door(
    handler, channels, fake_redis: FakeRedis, until: dict[str, str], answer: dict[str, str]
):
    fields = {name: {"type": "string", "format": "date-time"} for name in ("at", "until")}
    note = {"type": "string"}
    schema = split_schema({"type": "object", "properties": {**fields, "note": note}}, (), "Asia/Jerusalem")
    labels = payload_labels(schema["properties"])
    await reserve_pending(
        PHONE_NUMBER_ID,
        WA_ID,
        "https://app.example/api/interactions/callback/ticket-1",
        datetime.now(UTC) + timedelta(minutes=5),
        interaction_id="int-1",
        schema=schema,
        form_names={label: key for key, label in labels.items()},
    )
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    filled = {"at__date": "2026-07-01", "at__time": "9:30", "note": "", **until}
    reply = {"flow_token": "int-1", **{labels[name]: value for name, value in filled.items()}}
    await handler(signed_request(form_reply_payload(reply)))

    (call,) = channels.inbound_calls
    assert call.answer == answer


async def test_a_notify_forms_date_and_time_is_accepted_as_the_instant_in_its_zone(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    token = f"{_NF_PREFIX}{_seed_schema_cache(fake_redis, _SPLIT_SCHEMA)}:cafef00d"
    reply = {"flow_token": token, **_split_reply(at__date="2026-07-01", at__time="09:30")}
    await handler(signed_request(form_reply_payload(reply)))

    (call,) = stub_app.conversations.accept_calls
    assert call["form"] == {"at": "2026-07-01T09:30:00+03:00"}
    assert call["text"] == "When: 2026-07-01T09:30:00+03:00"


async def test_a_notify_forms_typed_time_is_accepted_with_two_hour_digits(
    waba_env, handler, stub_app, channels, fake_redis: FakeRedis
):
    schema = {"type": "object", "properties": {"at": {"type": "string", "format": "time", "title": "At"}}}
    token = f"{_NF_PREFIX}{_seed_schema_cache(fake_redis, schema)}:cafef00d"
    await handler(signed_request(form_reply_payload({"flow_token": token, "At": "9:30"})))

    (call,) = stub_app.conversations.accept_calls
    assert call["form"] == {"at": "09:30"}
    assert call["text"] == "At: 09:30"


# --- a field the answers hide is not sent on ------------------------------------------------


def _owner_form(**fields: dict[str, Any]) -> dict[str, Any]:
    owner = {"type": "string", "title": "Owner", "enum": ["Ana", "Ben"]}
    return {"type": "object", "properties": {"owner": owner, **fields}}


@pytest.mark.parametrize(
    ("owner", "form", "text"),
    [
        ("Ana", {"owner": "Ana", "team": "blue", "agree": False}, "Owner: Ana\nTeam: blue\nAgree: false"),
        ("Ben", {"owner": "Ben"}, "Owner: Ben"),
    ],
)
async def test_a_notify_forms_hidden_field_is_neither_in_its_values_nor_in_its_text(
    waba_env, handler, stub_app, fake_redis: FakeRedis, owner: str, form: dict[str, Any], text: str
):
    shown = {"visibleWhen": {"field": "owner", "equals": "Ana"}}
    schema = _owner_form(
        team={"type": "string", "title": "Team", **shown}, agree={"type": "boolean", "title": "Agree", **shown}
    )
    token = f"{_NF_PREFIX}{_seed_schema_cache(fake_redis, schema)}:cafef00d"
    values = {"owner": owner, "team": "blue", "agree": False}
    labels = payload_labels(schema["properties"])
    reply = {"flow_token": token, **{labels[name]: value for name, value in values.items()}}

    await handler(signed_request(form_reply_payload(reply)))

    (call,) = stub_app.conversations.accept_calls
    assert (call["form"], call["text"]) == (form, text)


@pytest.mark.parametrize(
    ("owner", "note", "at", "form"),
    [
        (
            "Ana",
            "x",
            {"at__date": "2026-07-01", "at__time": "09:30"},
            {"owner": "Ana", "note": "x", "at": "2026-07-01T09:30:00+03:00"},
        ),
        ("Ana", "x", {"at__date": "", "at__time": ""}, {"owner": "Ana"}),
        ("Ben", "", {"at__date": "2026-07-01", "at__time": "09:30"}, {"owner": "Ben"}),
    ],
)
async def test_a_notify_forms_date_and_time_is_hidden_and_shows_a_field_as_one_field(
    waba_env, handler, stub_app, fake_redis: FakeRedis, owner: str, note: str, at: dict[str, str], form: dict[str, Any]
):
    schema = split_schema(
        _owner_form(
            at={"type": "string", "format": "date-time", "visibleWhen": {"field": "owner", "equals": "Ana"}},
            note={"type": "string", "visibleWhen": {"field": "at", "notEmpty": True}},
        ),
        (),
        "Asia/Jerusalem",
    )
    token = f"{_NF_PREFIX}{_seed_schema_cache(fake_redis, schema)}:cafef00d"
    labels = payload_labels(schema["properties"])
    values = {"owner": owner, "note": note, **at}
    reply = {"flow_token": token, **{labels[name]: value for name, value in values.items()}}

    await handler(signed_request(form_reply_payload(reply)))

    (call,) = stub_app.conversations.accept_calls
    assert call["form"] == form


@pytest.mark.parametrize(
    ("time_format", "listed", "written"),
    [("time", "9:30", "09:30"), ("date-time", "2026-07-01T09:30", "2026-07-01T09:30:00+02:00")],
)
async def test_a_listed_time_is_drawn_in_its_words_and_submitted_in_its_one_spelling(
    waba_env, handler, stub_app, fake_redis: FakeRedis, time_format: str, listed: str, written: str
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
    schema = split_schema(schema, (), "Europe/Paris")
    drawn = build_flow_data(schema, None, None)
    (option,) = next(rows for key, rows in drawn.items() if key.endswith("ds"))
    assert option["id"] == written
    assert listed.startswith(option["title"].rstrip("…"))

    token = f"{_NF_PREFIX}{_seed_schema_cache(fake_redis, schema)}:cafef00d"
    labels = payload_labels(schema["properties"])
    await handler(
        signed_request(form_reply_payload({"flow_token": token, labels["at"]: option["id"], labels["note"]: "x"}))
    )
    (call,) = stub_app.conversations.accept_calls
    assert call["form"] == {"at": written, "note": "x"}
