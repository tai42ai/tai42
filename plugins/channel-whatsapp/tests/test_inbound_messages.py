"""The per-message-type router — the known-contact marker, the read receipt,
and the error-notice / unhandled-type dispatch fallbacks."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.channels import InboundAnswerOutcome
from tai42_contract.conversations import InboundRejectionReason
from tai42_kit.clients.testing import queued_response

from tai42_channel_whatsapp.correlation import reserve_pending

from .conftest import (
    _CONTACT_KEY,
    _SEEN_KEY,
    _WAMID,
    PHONE_NUMBER_ID,
    WA_ID,
    FakeHttpx,
    FakeRedis,
    _params_envelope,
    _seed_pending,
    interactive_payload,
    make_connection,
    make_delivery,
    message_payload,
    signed_request,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")


# --- The sender: a number, or the vendor's id where the number is withheld ---

_VENDOR_ID = "US.13491208655302741918"


def _message_by_id(**fields: Any) -> dict[str, Any]:
    payload = message_payload(**fields)
    message = payload["entry"][0]["changes"][0]["value"]["messages"][0]
    del message["from"]
    message["from_user_id"] = _VENDOR_ID
    return payload


async def test_a_person_who_withholds_their_number_is_heard_under_the_vendors_id(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    result = await handler(signed_request(_message_by_id(text="hello")))

    assert result.status_code == 200
    (call,) = stub_app.conversations.accept_calls
    assert (call["client_address"], call["cap_key"], call["text"]) == (_VENDOR_ID, _VENDOR_ID, "hello")
    assert f"channel:whatsapp:known-contact:{PHONE_NUMBER_ID}:{_VENDOR_ID}" in fake_redis.store
    assert f"channel:whatsapp:reply-window:{PHONE_NUMBER_ID}:{_VENDOR_ID}" in fake_redis.store


async def test_a_person_known_by_the_vendors_id_answers_their_question(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    delivery = make_delivery()
    await reserve_pending(
        PHONE_NUMBER_ID, _VENDOR_ID, delivery.callback_url, delivery.timeout_at, interaction_id="int-1"
    )
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    await handler(signed_request(_message_by_id(text="yes")))

    (call,) = channels.inbound_calls
    assert call.correlation_key == f"{PHONE_NUMBER_ID}:{_VENDOR_ID}"
    assert (call.bridge.client_address, call.bridge.cap_key) == (_VENDOR_ID, _VENDOR_ID)
    assert stub_app.conversations.accept_calls == []


async def test_a_refused_message_of_a_person_known_by_the_vendors_id_is_answered_there(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await handler(signed_request(_message_by_id(text="   ")))

    (call,) = stub_app.conversations.rejected_calls
    assert call["recipient"] == _VENDOR_ID


async def test_a_message_that_names_both_keeps_the_number_as_the_address(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    payload = message_payload(text="hello")
    payload["entry"][0]["changes"][0]["value"]["messages"][0]["from_user_id"] = _VENDOR_ID

    await handler(signed_request(payload))

    (call,) = stub_app.conversations.accept_calls
    assert call["client_address"] == WA_ID


# --- Known-contact marker (template recipient policy) -------------------------


async def test_inbound_text_records_known_contact_marker(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await handler(signed_request(message_payload(text="hello")))

    assert _CONTACT_KEY in fake_redis.store
    assert fake_redis.ttls[_CONTACT_KEY] == 30 * 86_400  # default window, in seconds


async def test_inbound_unknown_type_records_marker_before_type_drop(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A participant who sent an unmodelled type still opened Meta's window: the marker is
    # written even though that message itself is dropped (no bridge turn).
    result = await handler(signed_request(message_payload(msg_type="system")))

    assert result.status_code == 200
    assert _CONTACT_KEY in fake_redis.store  # marker written before the type drop
    assert stub_app.conversations.accept_calls == []  # unmodelled type dropped
    assert fake_redis.store[_SEEN_KEY] == "done"  # handled: a redelivery is skipped


async def test_inbound_interactive_tap_records_known_contact_marker(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    await handler(signed_request(interactive_payload(reply_id="int-1:0", title="x")))

    assert _CONTACT_KEY in fake_redis.store


async def test_inbound_window_zero_writes_no_marker(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("CHANNEL_WHATSAPP_TEMPLATE_CONTACT_WINDOW_DAYS", "0")
    reset_all_settings()

    await handler(signed_request(message_payload(text="hello")))

    assert _CONTACT_KEY not in fake_redis.store  # allowlist-only mode: no tracking


async def test_an_inbound_message_marks_its_contact_for_the_numbers_own_window(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    stub_app.connectors.hold(make_connection(settings={"template_contact_window_days": 7}))

    await handler(signed_request(message_payload(text="hello")))

    assert fake_redis.ttls[_CONTACT_KEY] == 7 * 86_400


# --- Inbound read receipt ----------------------------------------------------

_READ_URL = f"https://graph.facebook.com/v23.0/{PHONE_NUMBER_ID}/messages"
_READ_BODY = {
    "messaging_product": "whatsapp",
    "status": "read",
    "message_id": _WAMID,
}


async def test_inbound_fires_read_receipt_before_branches(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A bridge (uncorrelated) text marks the inbound read: the read-only Graph v23.0
    # body (no typing_indicator) to /{phone_number_id}/messages, Bearer-authed, and
    # the message still bridges. The typing indicator is the loop's job.
    result = await handler(signed_request(message_payload(text="looks good")))

    assert result.status_code == 200
    assert len(fake_httpx.typing_calls) == 1
    signal = fake_httpx.typing_calls[0]
    assert signal["url"] == _READ_URL
    assert signal["json"] == _READ_BODY
    assert "typing_indicator" not in signal["json"]
    assert signal["headers"]["Authorization"].startswith("Bearer ")
    assert len(stub_app.conversations.accept_calls) == 1  # bridge still reached


async def test_correlated_question_reply_fires_read_receipt(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # Firing at handle_message (before the type branches) also covers a reply that
    # correlates to a pending question — the path that never reaches the bridge.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED

    result = await handler(signed_request(message_payload(text="yes please")))

    assert result.status_code == 200
    assert [c["json"] for c in fake_httpx.typing_calls] == [_READ_BODY]  # read receipt fired
    assert channels.inbound_calls[0].answer == "yes please"  # the answer reached the ladder
    assert stub_app.conversations.accept_calls == []  # correlation hit, not the bridge


async def test_read_receipt_delivery_failure_is_logged_and_batch_survives(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A 5xx on the read-receipt send is classified by `send_request` into ChannelDeliveryError,
    # caught, and logged at WARNING — the inbound still 200-acks (never a 5xx that
    # would make Meta redeliver the whole batch) and the message still bridges.
    fake_httpx.typing_response = queued_response(500, text="messages endpoint down")

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(message_payload(text="looks good")))

    assert result.status_code == 200
    assert len(fake_httpx.typing_calls) == 1  # the receipt was attempted
    assert any("read receipt" in record.message and "HTTP 500" in record.message for record in caplog.records)
    assert "messages endpoint down" not in caplog.text
    assert len(stub_app.conversations.accept_calls) == 1  # bridge still reached


# --- Error-notice / unhandled-type dispatch fallbacks -------------------------


async def test_unsupported_type_error_notice_replies_and_warns(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A Meta inbound error notice whose code is 131051 ("Unsupported message type") names
    # participant content the channel cannot receive: still logged at WARNING and never bridged,
    # AND replied to once via the generic rejection facet, deduped per wamid.
    message = {
        "id": _WAMID,
        "from": WA_ID,
        "type": "unsupported",
        "errors": [{"code": 131051, "title": "Unsupported message type"}],
    }
    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_params_envelope(message)))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []  # never bridged
    (rejected,) = stub_app.conversations.rejected_calls
    assert rejected["channel_id"] == "whatsapp"
    assert rejected["recipient"] == WA_ID
    assert rejected["sender_identity"] == PHONE_NUMBER_ID
    assert rejected["kind"] == "Unsupported message type"
    assert rejected["reason"] == InboundRejectionReason.UNSUPPORTED_TYPE
    assert any("error notice" in record.message and "131051" in record.getMessage() for record in caplog.records)
    assert _SEEN_KEY in fake_redis.store


async def test_other_code_error_notice_stays_warning_only(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # An error notice with any other code is an operator-facing vendor signal, not participant
    # content the channel failed to bridge: WARNING only, no reply, no event.
    message = {
        "id": _WAMID,
        "from": WA_ID,
        "type": "unsupported",
        "errors": [{"code": 131047, "title": "Re-engagement message", "error_data": {"details": "typed-by-a-person"}}],
    }
    with caplog.at_level("WARNING"):
        result = await handler(signed_request(_params_envelope(message)))

    assert result.status_code == 200
    assert stub_app.conversations.rejected_calls == []
    assert stub_app.conversations.accept_calls == []
    assert any("error notice" in record.message and "131047" in record.getMessage() for record in caplog.records)
    assert "typed-by-a-person" not in caplog.text


async def test_unknown_content_type_replies_and_infos(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # An unhandled participant CONTENT type (not a non-content notification) is logged at INFO
    # AND replied to once via the generic rejection facet with the type as the kind.
    with caplog.at_level("INFO"):
        result = await handler(signed_request(message_payload(msg_type="hologram")))

    assert result.status_code == 200
    (rejected,) = stub_app.conversations.rejected_calls
    assert rejected["kind"] == "hologram"
    assert rejected["recipient"] == WA_ID
    assert rejected["sender_identity"] == PHONE_NUMBER_ID
    assert rejected["reason"] == InboundRejectionReason.UNSUPPORTED_TYPE
    assert any(
        record.levelname == "INFO" and "hologram" in record.getMessage() and "unhandled" in record.getMessage()
        for record in caplog.records
    )
    assert _SEEN_KEY in fake_redis.store


@pytest.mark.parametrize("msg_type", ["system", "request_welcome"])
async def test_non_content_notice_type_stays_info_only(
    msg_type: str, handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A vendor non-content notification (system / welcome-request) is not participant content:
    # logged at INFO, never replied to; its wamid is handled, so a redelivery is skipped.
    with caplog.at_level("INFO"):
        result = await handler(signed_request(message_payload(msg_type=msg_type)))

    assert result.status_code == 200
    assert stub_app.conversations.rejected_calls == []
    assert stub_app.conversations.accept_calls == []
    assert fake_redis.store[_SEEN_KEY] == "done"
    assert any(
        record.levelname == "INFO" and msg_type in record.getMessage() and "unhandled" in record.getMessage()
        for record in caplog.records
    )


async def test_duplicate_unsupported_delivery_sends_no_second_reply(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A Meta redelivery of the same unsupported-type notice (same wamid) is short-circuited by
    # the wamid claim: exactly one reply, never a second.
    message = {
        "id": _WAMID,
        "from": WA_ID,
        "type": "unsupported",
        "errors": [{"code": 131051, "title": "Unsupported message type"}],
    }
    await handler(signed_request(_params_envelope(message)))
    await handler(signed_request(_params_envelope(message)))

    assert len(stub_app.conversations.rejected_calls) == 1


async def test_two_overlapping_deliveries_of_one_unsupported_message_send_one_reply(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    # Meta may redeliver a webhook while the first delivery is still sending its notice: the
    # wamid is claimed before any side effect, so the overlapping copy sends nothing.
    message = {
        "id": _WAMID,
        "from": WA_ID,
        "type": "unsupported",
        "errors": [{"code": 131051, "title": "Unsupported message type"}],
    }
    gate = asyncio.Event()
    sent: list[dict[str, Any]] = []

    async def slow_notice(**kwargs: Any) -> None:
        sent.append(kwargs)
        await gate.wait()

    monkeypatch.setattr(stub_app.conversations, "notify_inbound_rejected", slow_notice)

    async def open_gate() -> None:
        for _ in range(50):
            await asyncio.sleep(0)
        gate.set()

    await asyncio.gather(
        handler(signed_request(_params_envelope(message))),
        handler(signed_request(_params_envelope(message))),
        open_gate(),
    )

    assert len(sent) == 1


async def test_unhandled_message_type_logged_at_info_naming_the_type(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    # A vendor non-content notification (``system``) is not bridged, and the log names the type
    # at INFO so an operator sees WHAT was not bridged.
    with caplog.at_level("INFO"):
        result = await handler(signed_request(message_payload(msg_type="system")))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []
    assert any(
        record.levelname == "INFO" and "system" in record.getMessage() and "unhandled" in record.getMessage()
        for record in caplog.records
    )
