"""The webhook route and payload traversal — batching (every message and every
status processed), and odd/empty/type-confused envelope shapes acked not 500'd."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.channels import AnswerForwardError, InboundAnswerOutcome
from tai42_contract.conversations import DeliveryReceipt

from .conftest import (
    _SEEN_KEY,
    _WAMID,
    ACCESS_TOKEN,
    CONNECTION_ID,
    PHONE_NUMBER_ID,
    WA_ID,
    FakeHttpx,
    FakeRedis,
    _pending_intact,
    _seed_pending,
    make_connection,
    message_payload,
    signed_request,
    status_payload,
)

pytestmark = pytest.mark.usefixtures("whatsapp_env")


# --- Batching: every message and every status is processed ---------------------


async def test_batched_messages_all_bridge(handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A single value carries two messages; BOTH must bridge (not just messages[0]),
    # or the second is permanently lost after the 200-ack.
    payload = message_payload(wamid="wamid.M1", text="first")
    value = payload["entry"][0]["changes"][0]["value"]
    value["messages"].append({"id": "wamid.M2", "from": WA_ID, "type": "text", "text": {"body": "second"}})

    result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert [c["provider_message_id"] for c in stub_app.conversations.accept_calls] == ["wamid.M1", "wamid.M2"]
    assert [c["text"] for c in stub_app.conversations.accept_calls] == ["first", "second"]


async def test_batched_message_lookuperror_continues_to_next(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # An unrouted (LookupError) first message is logged+skipped; the second is still
    # attempted (a per-message drop must not abandon the rest of the batch).
    stub_app.conversations.accept_error = LookupError("no channel conversation route matches")
    payload = message_payload(wamid="wamid.M1", text="first")
    value = payload["entry"][0]["changes"][0]["value"]
    value["messages"].append({"id": "wamid.M2", "from": WA_ID, "type": "text", "text": {"body": "second"}})

    result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert [c["provider_message_id"] for c in stub_app.conversations.accept_calls] == ["wamid.M1", "wamid.M2"]


async def test_batched_failing_reply_does_not_starve_independent_bridge(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # m1 is a correlated reply whose claim persistently fails; m2 is an
    # independent bridge message for a different wa_id. m1's propagating failure
    # must NOT abandon m2: m2 bridges on the first attempt, the batch still 5xx's
    # so the un-acked m1 redelivers, and on redelivery m2 is wamid-skipped (never
    # double-bridged). Reverting to an early raise leaves accept_calls empty here.
    await _seed_pending()  # pending for (PHONE_NUMBER_ID, WA_ID) — m1 correlates
    payload = message_payload(wamid="wamid.M1", text="the answer")
    value = payload["entry"][0]["changes"][0]["value"]
    value["messages"].append({"id": "wamid.M2", "from": "15559990002", "type": "text", "text": {"body": "independent"}})
    # m1 correlates (a pending exists) so it reaches the ladder, which raises; m2 has no
    # pending so it never reaches the ladder — it bridges independently.
    channels.inbound_error = AnswerForwardError("the question's submit check failed: boom")

    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(payload))

    assert [c["provider_message_id"] for c in stub_app.conversations.accept_calls] == ["wamid.M2"]  # m2 committed
    assert await _pending_intact(fake_redis)  # m1's ask kept — it retries on redelivery
    assert "channel:whatsapp:seen:wamid.M1" not in fake_redis.store  # m1 un-acked
    assert "channel:whatsapp:seen:wamid.M2" in fake_redis.store  # m2 acked

    # Redelivery: m1 fails again (ladder still raises), m2 is dedupe-skipped (no re-bridge).
    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(payload))

    assert [c["provider_message_id"] for c in stub_app.conversations.accept_calls] == ["wamid.M2"]  # still once
    assert len(channels.inbound_calls) == 2  # m1 reached the ladder twice; m2 never (no pending)


async def test_status_infra_failure_reraises_but_later_message_commits(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # A status whose record_delivery_status raises a non-LookupError (infra) 5xx's
    # so Meta redelivers — but a message batched in the same value still bridges
    # and commits its dedupe first (no head-of-line starvation on the status path).
    stub_app.conversations.status_error = RuntimeError("delivery store unavailable")
    payload = message_payload(wamid="wamid.MSG", text="hello")
    value = payload["entry"][0]["changes"][0]["value"]
    value["statuses"] = [{"id": "wamid.OUT", "status": "delivered", "recipient_id": WA_ID}]

    with pytest.raises(RuntimeError, match="delivery store unavailable"):
        await handler(signed_request(payload))

    assert [c["provider_message_id"] for c in stub_app.conversations.accept_calls] == ["wamid.MSG"]  # committed
    assert "channel:whatsapp:seen:wamid.MSG" in fake_redis.store


async def test_batched_statuses_two_entries_all_settle(handler, stub_app):
    # Two entries, each carrying one status; BOTH must settle (the status path must
    # iterate every entry/value, not just the first).
    payload = status_payload(wamid="wamid.S1", state="delivered")
    second = status_payload(wamid="wamid.S2", state="failed")
    payload["entry"].append(second["entry"][0])

    result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert [c["provider_message_id"] for c in stub_app.conversations.status_calls] == ["wamid.S1", "wamid.S2"]
    assert [c["status"] for c in stub_app.conversations.status_calls] == [
        DeliveryReceipt.DELIVERED,
        DeliveryReceipt.FAILED,
    ]


async def test_type_confused_envelope_is_not_5xx(handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A well-signed but type-confused envelope (non-object entry/change/metadata,
    # non-list changes, non-object message and status items) must be 200-acked,
    # never AttributeError -> 500.
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            "not-a-dict",
            {"id": "A", "changes": "not-a-list"},
            {
                "id": "B",
                "changes": [
                    "not-a-dict",
                    {
                        "field": "messages",
                        "value": {"metadata": ["nope"], "messages": ["not-a-dict", 42], "statuses": ["not-a-dict"]},
                    },
                ],
            },
        ],
    }

    result = await handler(signed_request(payload))

    assert result.status_code < 500
    assert stub_app.conversations.accept_calls == []
    assert stub_app.conversations.status_calls == []


async def test_an_item_that_is_no_object_is_logged_by_its_place_and_kind_without_its_content(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    typed = "typed-by-a-person"
    value = {"messages": [typed, [typed]], "statuses": [typed]}
    payload = {
        "object": "whatsapp_business_account",
        "entry": [typed, {"id": "B", "changes": [[typed], {"field": "messages", "value": value}]}],
    }

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert caplog.messages == [
        "whatsapp entry[0] is not an object but str; skipping",
        "whatsapp changes[0] of the account B is not an object but list; skipping",
        "whatsapp statuses[0] is not an object but str; skipping",
        "whatsapp messages[0] is not an object but str; skipping",
        "whatsapp messages[1] is not an object but list; skipping",
    ]
    assert typed not in "".join(repr(vars(record)) for record in caplog.records)


async def test_dict_payload_with_non_list_entry_is_acked(handler, stub_app):
    # A well-signed object payload whose "entry" is not a list carries nothing to
    # act on — 200-acked, no effect.
    result = await handler(signed_request({"object": "whatsapp_business_account", "entry": "not-a-list"}))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []


async def test_unknown_change_shape_is_acked(handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx):
    # A change carrying neither messages nor statuses (e.g. a phone number update)
    # is acked with no effect.
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "X", "changes": [{"field": "phone_number_name_update", "value": {"decision": "APPROVED"}}]}],
    }
    result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []
    assert stub_app.conversations.status_calls == []


async def test_empty_entry_is_acked(handler, stub_app):
    result = await handler(signed_request({"object": "whatsapp_business_account", "entry": []}))

    assert result.status_code == 200


async def test_non_object_json_payload_is_acked(handler, stub_app):
    # A well-signed body that is valid JSON but not an object (e.g. a bare list)
    # carries no entry/changes to act on — acked, no effect.
    result = await handler(signed_request([]))

    assert result.status_code == 200
    assert stub_app.conversations.accept_calls == []


# --- The number's connection ---------------------------------------------------


def _change(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["entry"][0]["changes"][0]


async def test_the_connection_is_read_once_for_a_values_messages_and_before_the_claim(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    seen_at_read: list[bool] = []
    resolve = stub_app.connectors.resolve_by_account

    async def resolve_by_account(connector_id: str, account_identity: str) -> Any:
        seen_at_read.append(_SEEN_KEY in fake_redis.store)
        return await resolve(connector_id, account_identity)

    monkeypatch.setattr(stub_app.connectors, "resolve_by_account", resolve_by_account)
    payload = message_payload(text="first")
    _change(payload)["value"]["messages"].append(
        {"id": "wamid.M2", "from": WA_ID, "type": "text", "text": {"body": "second"}}
    )

    await handler(signed_request(payload))

    assert seen_at_read == [False]
    assert stub_app.connectors.reads == [("account", PHONE_NUMBER_ID)]
    assert [call["text"] for call in stub_app.conversations.accept_calls] == ["first", "second"]
    # The read receipt goes out with the connection's own token.
    assert [call["headers"]["Authorization"] for call in fake_httpx.typing_calls] == [f"Bearer {ACCESS_TOKEN}"] * 2


async def test_each_value_of_a_batch_goes_under_its_own_numbers_connection(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    stub_app.connectors.hold(make_connection("00000000-0000-4000-8000-000000000002", "222", access_token="token-2"))
    payload = message_payload(wamid="wamid.A", text="to A")
    payload["entry"].append(message_payload(wamid="wamid.B", phone_number_id="222", text="to B")["entry"][0])

    await handler(signed_request(payload))

    assert [call["our_identity"] for call in stub_app.conversations.accept_calls] == [PHONE_NUMBER_ID, "222"]
    assert [call["headers"]["Authorization"] for call in fake_httpx.typing_calls] == [
        f"Bearer {ACCESS_TOKEN}",
        "Bearer token-2",
    ]


@pytest.mark.parametrize("case", ["no connection", "a refused one", "no number named"])
async def test_a_message_to_a_number_no_connection_serves_is_logged_and_dropped_before_the_claim(
    case, handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx, caplog: pytest.LogCaptureFixture
):
    await _seed_pending()
    kept = dict(fake_redis.store)
    payload = message_payload(text="hello")
    if case == "no connection":
        stub_app.connectors.drop(CONNECTION_ID)
        reason = f"the number {PHONE_NUMBER_ID} has no connection"
    elif case == "a refused one":
        reason = "The connection is not served."
        stub_app.connectors.refuse(CONNECTION_ID, reason)
    else:
        del _change(payload)["value"]["metadata"]
        reason = "the webhook names no phone_number_id"

    with caplog.at_level("WARNING"):
        result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert fake_redis.store == kept  # no claim, no contact, the open question untouched
    assert channels.inbound_calls == []
    assert stub_app.conversations.accept_calls == []
    assert stub_app.conversations.rejected_calls == []
    assert fake_httpx.typing_calls == []
    assert f"whatsapp inbound {_WAMID} dropped: {reason}" in caplog.messages


async def test_a_dropped_value_leaves_the_rest_of_the_batch(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    payload = message_payload(wamid="wamid.GONE", phone_number_id="999", text="to nobody")
    payload["entry"].append(message_payload(wamid="wamid.OK", text="to us")["entry"][0])

    result = await handler(signed_request(payload))

    assert result.status_code == 200
    assert [call["provider_message_id"] for call in stub_app.conversations.accept_calls] == ["wamid.OK"]


async def test_a_failing_connection_read_fails_the_batch_after_its_other_values(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    resolve = stub_app.connectors.resolve_by_account

    async def resolve_by_account(connector_id: str, account_identity: str) -> Any:
        if account_identity == "999":
            raise RuntimeError("connection store unavailable")
        return await resolve(connector_id, account_identity)

    monkeypatch.setattr(stub_app.connectors, "resolve_by_account", resolve_by_account)
    payload = message_payload(wamid="wamid.FAILS", phone_number_id="999")
    payload["entry"].append(message_payload(wamid="wamid.OK")["entry"][0])

    with pytest.raises(RuntimeError, match="connection store unavailable"):
        await handler(signed_request(payload))

    assert [call["provider_message_id"] for call in stub_app.conversations.accept_calls] == ["wamid.OK"]
    assert "channel:whatsapp:seen:wamid.FAILS" not in fake_redis.store


async def test_a_delivery_status_reads_no_connection(handler, stub_app):
    stub_app.connectors.drop(CONNECTION_ID)

    result = await handler(signed_request(status_payload()))

    assert result.status_code == 200
    assert len(stub_app.conversations.status_calls) == 1
    assert stub_app.connectors.reads == []


# --- Overlapping deliveries of one wamid ------------------------------------------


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


async def test_a_blank_text_redelivered_while_the_first_is_handled_is_refused_503_and_notified_once(
    handler, stub_app, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    entered, resume = _park(stub_app.conversations, "notify_inbound_rejected", monkeypatch)

    first = asyncio.ensure_future(handler(signed_request(message_payload(text="   "))))
    await entered.wait()
    second = await handler(signed_request(message_payload(text="   ")))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 200
    assert len(stub_app.conversations.rejected_calls) == 1
    third = await handler(signed_request(message_payload(text="   ")))
    assert third.status_code == 200
    assert len(stub_app.conversations.rejected_calls) == 1


async def test_a_reply_redelivered_while_the_first_is_handled_is_refused_503_and_never_bridged(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx, monkeypatch: pytest.MonkeyPatch
):
    # A second pass would find the ask already released by the first and bridge the answer as a new turn.
    await _seed_pending()
    channels.inbound_outcome = InboundAnswerOutcome.FORWARDED
    entered, resume = _park(channels, "handle_inbound_answer", monkeypatch)

    first = asyncio.ensure_future(handler(signed_request(message_payload(text="the answer"))))
    await entered.wait()
    second = await handler(signed_request(message_payload(text="the answer")))
    resume.set()

    assert second.status_code == 503
    assert (await first).status_code == 200
    assert len(channels.inbound_calls) == 1
    assert stub_app.conversations.accept_calls == []


async def test_a_real_failure_in_the_batch_outranks_a_message_in_flight(
    handler, stub_app, channels, fake_redis: FakeRedis, fake_httpx: FakeHttpx
):
    # m1 is being handled by another delivery; m2 reaches a ladder that fails. The failure stays a loud
    # 5xx; m1 is untouched and acks on the redelivery once its first delivery finished.
    await _seed_pending()
    payload = message_payload(wamid="wamid.M1", text="hello")
    value = payload["entry"][0]["changes"][0]["value"]
    value["messages"].append({"id": "wamid.M2", "from": WA_ID, "type": "text", "text": {"body": "the answer"}})
    fake_redis.store["channel:whatsapp:seen:wamid.M1"] = "another-delivery-token"
    channels.inbound_error = AnswerForwardError("the question's submit check failed: boom")

    with pytest.raises(AnswerForwardError, match="submit check failed"):
        await handler(signed_request(payload))

    assert fake_redis.store["channel:whatsapp:seen:wamid.M1"] == "another-delivery-token"
    assert "channel:whatsapp:seen:wamid.M2" not in fake_redis.store
    assert _SEEN_KEY not in fake_redis.store
