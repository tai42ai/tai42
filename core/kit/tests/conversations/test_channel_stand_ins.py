"""The channel stand-ins: the ``channels`` facet records registrations, receipts and inbound
answers and plays the set ladder outcome, the ``conversations`` facet records what a door bridges,
applies delivery receipts to seeded records and answers the seeded route reads, the
correlation-store Redis keeps keys in memory and runs the scripts it holds, and the
inbound-delivery scripts run on any in-memory store."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from tai42_contract.channels import (
    AnswerClaim,
    AnswerClaimOutcome,
    InboundAnswerOutcome,
    MessageReactionIn,
    ReactionClaim,
)
from tai42_contract.conversations.receipts import DeliveryReceipt

from tai42_kit.conversations.inbound_claim import _CLAIM_LUA, _COMPLETE_LUA, _RELEASE_LUA
from tai42_kit.conversations.reply_window import _ADVANCE_REPLY_WINDOW_LUA
from tai42_kit.conversations.testing import (
    CorrelationStoreRedis,
    StubChannels,
    StubConversations,
    run_inbound_delivery_script,
)


class _Store:
    def __init__(self) -> None:
        self.released: list[str] = []

    async def release_correlation(self, key: str) -> None:
        self.released.append(key)


def test_a_channel_name_registers_once() -> None:
    channels = StubChannels()
    channels.register("b", "channel-b")
    channels.register("a", "channel-a")
    channels.declare_door("a", "module.a")
    with pytest.raises(ValueError, match="'a' is already registered"):
        channels.register("a", "again")
    assert (channels.get("a"), channels.names(), channels.declared_doors) == (
        "channel-a",
        ["a", "b"],
        [("a", "module.a")],
    )


@pytest.mark.parametrize(
    ("outcome", "released"),
    [
        (InboundAnswerOutcome.FORWARDED, ["key"]),
        (InboundAnswerOutcome.BRIDGED, ["key"]),
        (InboundAnswerOutcome.NO_CORRELATION, []),
    ],
)
async def test_an_inbound_answer_plays_the_set_outcome(outcome: InboundAnswerOutcome, released: list[str]) -> None:
    channels, store = StubChannels(), _Store()
    channels.inbound_outcome = outcome
    channels.inbound_retry_reason = "why"
    result = await channels.handle_inbound_answer(
        channel_id="c", correlation_key="key", answer="yes", store=store, bridge=None
    )
    assert (result.outcome, result.retry_reason, store.released) == (outcome, "why", released)
    assert channels.inbound_calls[0].answer == "yes"


async def test_a_claim_and_a_reaction_are_recorded_and_play_what_a_test_set() -> None:
    channels = StubChannels()
    claim = await channels.claim_answer(
        "https://h/cb/t1", "yes", medium_message_id="m1", params={"k": "v"}, locale="fr"
    )
    assert claim == AnswerClaim(AnswerClaimOutcome.ANSWERED)
    assert await channels.react("https://h/cb/t1", {"field": "size"}, {"size": "L"}, locale="fr") == ReactionClaim(
        update={}
    )
    call, reaction = channels.claim_calls[0], channels.react_calls[0]
    assert (call.callback_url, call.answer, call.medium_message_id, call.params, call.locale) == (
        "https://h/cb/t1",
        "yes",
        "m1",
        {"k": "v"},
        "fr",
    )
    assert (reaction.callback_url, reaction.event, reaction.values, reaction.locale) == (
        "https://h/cb/t1",
        {"field": "size"},
        {"size": "L"},
        "fr",
    )
    channels.claim_result = AnswerClaim(AnswerClaimOutcome.GONE)
    channels.react_result = ReactionClaim(gone=True)
    assert (await channels.claim_answer("u", "no", medium_message_id=None, params=None, locale=None)).outcome == "gone"
    assert (await channels.react("u", {}, {}, locale=None)).gone is True


async def test_a_set_claim_or_reaction_error_is_raised_until_reset() -> None:
    channels = StubChannels()
    channels.claim_error, channels.react_error = RuntimeError("claim down"), RuntimeError("reaction down")
    with pytest.raises(RuntimeError, match="claim down"):
        await channels.claim_answer("u", "no", medium_message_id=None, params=None, locale=None)
    with pytest.raises(RuntimeError, match="reaction down"):
        await channels.react("u", {}, {}, locale=None)
    channels.probe_interval = 5
    assert channels.probe_interval_seconds() == 5
    channels.reset()
    assert channels.claim_calls == channels.react_calls == []
    assert (channels.claim_error, channels.react_error, channels.probe_interval_seconds()) == (None, None, 300)


async def test_a_set_error_is_raised_and_reset_forgets_the_per_test_state() -> None:
    channels = StubChannels()
    channels.inbound_error = RuntimeError("ladder down")
    with pytest.raises(RuntimeError, match="ladder down"):
        await channels.handle_inbound_answer(
            channel_id="c", correlation_key="key", answer=None, store=_Store(), bridge=None
        )
    channels.send_receipt_result = True
    assert await channels.record_send_receipt("c", "m1", "sent") is True
    channels.reset()
    assert channels.inbound_calls == channels.send_receipt_calls == []
    assert (channels.inbound_outcome, channels.inbound_error) == (InboundAnswerOutcome.NO_CORRELATION, None)
    assert await channels.record_send_receipt("c", "m2", "sent") is False


_ACCEPTED = {
    "channel": "chat-line",
    "our_identity": "us",
    "client_address": "alice",
    "cap_key": "alice",
    "text": "hello",
    "provider_message_id": "m1",
    "medium_message_id": "m1",
    "reply_to_medium_message_id": None,
}


async def test_an_accept_records_its_named_options_and_answers_the_set_result() -> None:
    conversations = StubConversations(accept_options=("params", "form"))
    assert await conversations.accept(**_ACCEPTED, params={"k": "v"}) == "msg-stub-id"
    conversations.accept_error = RuntimeError("refused")
    with pytest.raises(RuntimeError, match="refused"):
        await conversations.accept(**_ACCEPTED)
    assert conversations.accept_calls == [
        {**_ACCEPTED, "params": {"k": "v"}, "form": None},
        {**_ACCEPTED, "params": None, "form": None},
    ]


async def test_an_accept_option_not_named_is_refused() -> None:
    conversations = StubConversations(accept_options=("params",))
    with pytest.raises(TypeError, match=r"\['location'\]"):
        await conversations.accept(**_ACCEPTED, location="here")
    assert conversations.accept_calls == []


async def test_a_message_reaction_is_recorded_and_raises_the_set_error() -> None:
    conversations = StubConversations(accept_options=())
    reaction = MessageReactionIn(
        event_id="ev-1", emoji="👍", removed=False, participant="alice", medium_message_id="m1"
    )
    call = {
        "channel": "chat-line",
        "our_identity": "us",
        "client_address": "alice",
        "cap_key": "alice",
        "reaction": reaction,
    }
    await conversations.accept_reaction(
        channel="chat-line", our_identity="us", client_address="alice", cap_key="alice", reaction=reaction
    )
    conversations.accept_reaction_error = LookupError("no thread")
    with pytest.raises(LookupError, match="no thread"):
        await conversations.accept_reaction("chat-line", "us", "alice", "alice", reaction)
    assert conversations.accept_reaction_calls == [call, call]
    assert conversations.accept_calls == []


async def test_a_rejection_notice_is_recorded() -> None:
    conversations = StubConversations(accept_options=())
    await conversations.notify_inbound_rejected(
        channel_id="chat-line", recipient="us", sender_identity=None, kind="unbound", reason="no route", locale="he"
    )
    assert conversations.rejected_calls == [
        {
            "channel_id": "chat-line",
            "recipient": "us",
            "sender_identity": None,
            "kind": "unbound",
            "reason": "no route",
            "locale": "he",
        }
    ]


@pytest.mark.parametrize(
    ("seeded", "after"),
    [
        ("pending_delivery", ("pending_delivery", {"m1": "delivered"})),
        ("provisional", ("delivered", {"m1": "delivered"})),
        ("failed", ("failed", {})),
    ],
)
async def test_a_receipt_applies_the_seam_contract_to_the_seeded_record(
    seeded: str, after: tuple[str, dict[str, str]]
) -> None:
    conversations = StubConversations(accept_options=())
    record = SimpleNamespace(delivery_status=seeded, receipts={})
    conversations.records["m1"] = record
    await conversations.record_delivery_status("chat-line", "m1", DeliveryReceipt.DELIVERED)
    await conversations.record_delivery_status("chat-line", "unseeded", DeliveryReceipt.FAILED, errors=["e"])
    assert (record.delivery_status, record.receipts) == after
    assert conversations.status_calls == [
        {"channel": "chat-line", "provider_message_id": "m1", "status": DeliveryReceipt.DELIVERED, "errors": None},
        {"channel": "chat-line", "provider_message_id": "unseeded", "status": DeliveryReceipt.FAILED, "errors": ["e"]},
    ]


@pytest.mark.parametrize("last", [DeliveryReceipt.DELIVERED, DeliveryReceipt.FAILED])
async def test_a_record_of_two_messages_settles_by_the_first_receipt_of_each(last: DeliveryReceipt) -> None:
    conversations = StubConversations(accept_options=())
    record = SimpleNamespace(delivery_status="provisional", receipts={})
    conversations.records.update(m1=record, m2=record)
    await conversations.record_delivery_status("chat-line", "m1", DeliveryReceipt.DELIVERED)
    await conversations.record_delivery_status("chat-line", "m1", DeliveryReceipt.FAILED)
    assert (record.delivery_status, record.receipts) == ("provisional", {"m1": "delivered"})
    await conversations.record_delivery_status("chat-line", "m2", last)
    assert (record.delivery_status, record.receipts) == (last.value, {"m1": "delivered", "m2": last.value})


async def test_a_set_receipt_error_is_raised_after_the_receipt_is_recorded() -> None:
    conversations = StubConversations(accept_options=())
    conversations.status_error = LookupError("untracked")
    with pytest.raises(LookupError, match="untracked"):
        await conversations.record_delivery_status("chat-line", "m1", DeliveryReceipt.DELIVERED)
    assert [call["provider_message_id"] for call in conversations.status_calls] == ["m1"]


async def test_a_route_is_read_by_the_principal_it_is_seeded_for() -> None:
    conversations = StubConversations(accept_options=())
    conversations.readable_routes.add(("chat-line", "us", "alice"))
    assert await conversations.reads_route("chat-line", "us", principal="alice") is True
    assert await conversations.reads_route("chat-line", "us", principal="bob") is False
    assert await conversations.reads_route("chat-line", "them", principal="alice") is False
    assert await conversations.reads_route("relay", "us", principal="alice") is False


async def test_the_string_commands_keep_keys_and_their_expiry() -> None:
    events: list[tuple[str, str]] = []
    redis = CorrelationStoreRedis(events)
    assert await redis.set("k", "v", ex=5) is True
    assert await redis.set("k", "w", nx=True) is None
    assert (await redis.get("k"), redis.ttls["k"], await redis.exists("k")) == ("v", 5, 1)
    assert await redis.getdel("k") == "v"
    assert (await redis.delete("k"), await redis.exists("k")) == (0, 0)
    assert events == [("redis_set", "k"), ("redis_set", "k")]


async def test_the_reply_window_advance_moves_the_close_time_forward_only() -> None:
    redis = CorrelationStoreRedis()
    assert await redis.eval(_ADVANCE_REPLY_WINDOW_LUA, 1, "w", 1000, 500, 1200) == 1
    assert (redis.store["w"], redis.pxat["w"]) == ("1500", 1500)
    assert await redis.eval(_ADVANCE_REPLY_WINDOW_LUA, 1, "w", 900, 500, 1200) == 0
    assert await redis.eval(_ADVANCE_REPLY_WINDOW_LUA, 1, "x", 100, 500, 1200) == 0
    with pytest.raises(AssertionError, match=r"^CorrelationStoreRedis\.eval was handed an unknown script"):
        await redis.eval("return 1", 0)


async def test_a_subclass_script_releases_only_the_named_interaction() -> None:
    redis = CorrelationStoreRedis()
    redis.scripts["release"] = redis.release_if_interaction
    redis.store["p"] = json.dumps({"interaction_id": "i1"})
    assert await redis.eval("release", 1, "p", "i2") == 0
    assert await redis.eval("release", 1, "p", "i1") == 1
    assert "p" not in redis.store
    assert redis.events == [("redis_eval", "p"), ("redis_eval", "p")]


async def test_the_inbound_delivery_scripts_claim_complete_and_release_a_delivery() -> None:
    redis = CorrelationStoreRedis()
    assert await redis.eval(_CLAIM_LUA, 1, "d", "t1", "30", "done") == 1
    assert (redis.store["d"], redis.ttls["d"]) == ("t1", 30)
    assert await redis.eval(_CLAIM_LUA, 1, "d", "t2", "30", "done") == -1
    assert await redis.eval(_COMPLETE_LUA, 1, "d", "t2", "60", "done") == 0
    assert await redis.eval(_COMPLETE_LUA, 1, "d", "t1", "60", "done") == 1
    assert (redis.store["d"], redis.ttls["d"]) == ("done", 60)
    assert await redis.eval(_CLAIM_LUA, 1, "d", "t3", "30", "done") == 0
    assert await redis.eval(_RELEASE_LUA, 1, "d", "t3") == 0
    assert await redis.eval(_RELEASE_LUA, 1, "d", "done") == 1
    assert "d" not in redis.store
    assert redis.events == [("redis_eval", "d")] * 7


def test_the_inbound_delivery_form_refuses_any_other_script() -> None:
    with pytest.raises(AssertionError, match="not an inbound-delivery script"):
        run_inbound_delivery_script("return 1", {}, {}, "d", ())
