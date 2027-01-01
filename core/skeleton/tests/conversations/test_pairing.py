"""The multichannel pairing turn: classification inside accept, link/redeem/unlink, the
first-contact greeting, and the redeem brute-force throttle."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

import pytest
from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
    OverlapPolicy,
    TargetConversationConfig,
    TurnSupersededError,
)
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.utils.data.string_util import hash_api_key
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_codes import ConversationPairCodeStore, MintingConversation
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import pairing as pairing_module

from .conftest import (
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _settle,
    _store,
    _wire_tool,
    record_is,
)
from .pairing_harness import (
    ASSISTANT_TARGET,
    LINK_CODE_RE,
    TOOL_TARGET,
    answer_of,
    mint_via_link,
    pairing_api_route,
    pairing_channel_route,
    pairing_tool_route,
    person_store,
    seed_target_config,
    wire_pairing,
)


def test_classify_is_exact_match_and_first_code_wins():
    from tai42_skeleton.conversations.pairing import Link, Passthrough, Redeem, Unlink, classify

    assert isinstance(classify("/link"), Link)
    assert isinstance(classify("  /link  "), Link)  # whole trimmed message
    assert isinstance(classify("/unlink"), Unlink)
    # Commands are whole-message: extra words make them plain text.
    assert isinstance(classify("/link please"), Passthrough)
    assert isinstance(classify("/unlink now"), Passthrough)
    # A code anywhere in the text redeems; the FIRST match wins.
    embedded = classify("here you go: LINK-ABCD1234 thanks")
    assert isinstance(embedded, Redeem)
    assert embedded.code == "LINK-ABCD1234"
    two = classify("LINK-AAAAAAAA or LINK-BBBBBBBB")
    assert isinstance(two, Redeem)
    assert two.code == "LINK-AAAAAAAA"
    # A malformed / too-short code is not a code.
    assert isinstance(classify("LINK-abc"), Passthrough)
    assert isinstance(classify("just a normal message"), Passthrough)


def test_classify_form_rendered_text_is_passthrough():
    # An ask-less form submission's rendered text is label:value lines. The command
    # grammar matches ONLY the whole trimmed message, so a label:value first line —
    # even one starting with a command literal — can never classify as a command.
    from tai42_skeleton.conversations.pairing import Passthrough, classify

    assert isinstance(classify("name: Alice\nsize: 42"), Passthrough)
    assert isinstance(classify("/link: yes\nname: Alice"), Passthrough)
    assert isinstance(classify("/unlink: true"), Passthrough)


async def test_link_mints_a_code_reply(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    route = pairing_channel_route()
    code = await mint_via_link(monkeypatch, conversations_env, route)
    assert code.startswith("LINK-")
    # A provisional person was created for the sender, and NO agent turn ran for /link.
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550001111", address="+15550002222"
    )
    assert person is not None


async def test_redeem_across_two_routes_merges_and_switches_the_person_thread(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")

    # addrA mints on route A.
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")

    # addrB redeems on route B — the redeem turn itself keys the PRE-merge route thread.
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)
    redeem_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    redeem_record = await _store().get_record(redeem_mid)
    assert redeem_record is not None
    assert redeem_record.thread_id == "bridge:line-b:+2000"  # not before: fixed at accept
    assert "linked" in (redeem_record.answer or "").lower()

    # The two addresses now belong to one person.
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}

    # The NEXT message from addrB keys the aggregated person thread.
    next_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "hi again",
        "PID-B2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    next_record = await _store().get_record(next_mid)
    assert next_record is not None
    assert next_record.thread_id == f"bridge:@person:{person.person_id}"


async def test_unlink_detaches_and_returns_to_the_route_thread(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)
    await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # /unlink from addrB detaches it back to its own provisional person.
    unlink_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "/unlink",
        "PID-U",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert "no longer linked" in (await answer_of(unlink_mid)).lower()

    solo = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert solo is not None
    assert [a.address for a in solo.addresses] == ["+2000"]

    # Its next message is back on the route thread (and not re-greeted — created=False).
    next_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "hi",
        "PID-U2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    next_record = await _store().get_record(next_mid)
    assert next_record is not None
    assert next_record.thread_id == "bridge:line-b:+2000"


async def test_unlink_on_a_never_linked_address_is_a_loud_answered_reply(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), channel)
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "/unlink",
        "PID-U",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "answered"  # distinguishable from the error outcome
    assert "nothing to unlink" in (record.answer or "").lower()


async def test_invalid_code_is_an_answered_uniform_reply(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "LINK-ZZZZZZZZ",
        "PID-X",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "answered"
    assert record.answer == built_in_text("pairing_code_invalid")


async def test_cross_target_redeem_is_an_answered_refusal(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    # A code minted on a DIFFERENT target: redeeming it here merges across targets and refuses.
    other = TargetConversationConfig(target_kind="tool", target_name="pinger", multichannel=True)
    conversations_env.seed_target_config(other)
    tool_route = ChannelConversationRoute(
        owner="svc",
        route_name="tool-line",
        door="channel:twilio",
        target_kind="tool",
        target_name="pinger",
        runs_as="svc",
        our_identity="+15557770000",
        runs_as_fingerprint="fp-1",
    )
    agent_route = pairing_channel_route(route_name="line-a", our_identity="+15550001111")

    # Mint on the tool target.
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(tool_route, agent_route), channel)
    tool_mint = await intake_module.accept(
        "twilio",
        "+15557770000",
        "+3000",
        "+3000",
        "/link",
        "PID-T",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    tool_mint_match = LINK_CODE_RE.search(await answer_of(tool_mint))
    assert tool_mint_match is not None
    code = tool_mint_match.group(0)

    # Redeem it on the AGENT target — cross-target merge is refused, answered.
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        code,
        "PID-C",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "answered"
    assert record.answer == built_in_text("pairing_code_invalid")


async def test_a_store_fault_mid_redeem_is_a_loud_error_outcome_not_invalid_code(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    # The merge (an infra round-trip) faults: NOT a pairing domain error, so it must take the
    # standard client-safe ERROR outcome, never masquerade as an invalid code.
    async def _boom(self, a, b):
        raise RuntimeError("redis reset mid-merge")

    monkeypatch.setattr(persons_module.ConversationPersonStore, "merge", _boom)
    mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == built_in_text("error")
    assert record.error is not None
    assert "redis reset" in record.error


async def test_a_store_fault_mid_redeem_uses_the_route_reply_texts_error_when_set(conversations_env, monkeypatch):
    # The pairing infra-fault path (turn.py:911) resolves the participant-facing reply through the
    # route: a route carrying ``reply_texts.error`` sends THAT custom notice, while the record's
    # internal ``error`` detail keeps the diagnosable wording.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999").model_copy(
        update={"reply_texts": reply_texts_in("es", error=spanish), "locale": "es"}
    )
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    async def _boom(self, a, b):
        raise RuntimeError("redis reset mid-merge")

    monkeypatch.setattr(persons_module.ConversationPersonStore, "merge", _boom)
    mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "error"
    # The participant sees the route's custom reply; the internal detail is untouched.
    assert record.answer == spanish
    assert record.error is not None
    assert "redis reset" in record.error


async def test_first_contact_greeting_prepends_to_the_answer_once(conversations_env, monkeypatch):
    seed_target_config(conversations_env, greeting_template="Welcome!")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), channel)

    first = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert (await answer_of(first)) == "Welcome!\n\necho: hi"

    # The SECOND message from the same address is past first contact — no greeting.
    second = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "again",
        "PID-2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert (await answer_of(second)) == "echo: again"


async def test_greeting_with_no_template_and_no_config_does_not_fire(conversations_env, monkeypatch):
    seed_target_config(conversations_env, greeting_template=None)
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert (await answer_of(mid)) == "echo: hi"


async def test_greeting_with_placeholder_mints_a_live_code(conversations_env, monkeypatch):
    seed_target_config(conversations_env, greeting_template="Hi! Pair with {pairing_code}")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await answer_of(mid)
    match = LINK_CODE_RE.search(answer)
    assert match is not None
    # The minted code is live: it redeems from another conversation.
    assert answer.startswith("Hi! Pair with LINK-")


@pytest.mark.parametrize(("own", "seconds"), [({}, 900), ({"pair_code_ttl_seconds": 60}, 60)])
async def test_a_code_minted_on_a_route_lives_as_long_as_the_route_says(conversations_env, monkeypatch, own, seconds):
    seed_target_config(conversations_env, greeting_template="Hi! Pair with {pairing_code}")
    route = pairing_channel_route(**own)
    wire_pairing(monkeypatch, FakeManager(route), FakeChannel())
    keyspace = ConversationsSettings().keyspace

    async def _code_answering(text: str, provider_message_id: str) -> str:
        mid = await intake_module.accept(
            "twilio",
            "+15550001111",
            "+2000",
            "+2000",
            text,
            provider_message_id,
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()
        match = LINK_CODE_RE.search(await answer_of(mid))
        assert match is not None
        return match.group(0)

    greeted = await _code_answering("hi", "PID-1")
    assert conversations_env.ttl_ms[keyspace.pair_code_key(hash_api_key(greeted))] == seconds * 1000
    linked = await _code_answering("/link", "PID-2")
    assert linked != greeted
    assert conversations_env.ttl_ms[keyspace.pair_code_key(hash_api_key(linked))] == seconds * 1000


async def test_first_contact_redeem_greets_and_links_in_one_reply(conversations_env, monkeypatch):
    # A first admitted message that is itself a redeem greets AND links.
    seed_target_config(conversations_env, greeting_template="Welcome!")
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    # addrB's FIRST message is the redeem.
    mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await answer_of(mid)
    assert answer.startswith("Welcome!\n\n")
    assert "linked" in answer.lower()


async def test_a_redeem_of_a_tool_minted_code_ensures_the_minting_side(conversations_env, monkeypatch):
    # A code whose minting address has no admitted inbound yet: the redeem side still honors
    # it, creating the minting provisional row, and the merge succeeds.
    seed_target_config(conversations_env)
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    wire_pairing(monkeypatch, FakeManager(route_b), FakeChannel())

    # Mint a code directly for an address that never sent an inbound (as the tool would).
    code, _expires = await ConversationPairCodeStore(ConversationsSettings()).mint(
        MintingConversation(
            target_kind="tool",
            target_name="assistant",
            route_name="line-a",
            door="channel:twilio",
            our_identity="+15550001111",
            address="+1000",
        ),
        900,
    )
    mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert "linked" in (await answer_of(mid)).lower()
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


async def test_a_locked_source_does_not_burn_a_valid_code_and_leaks_no_oracle(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "1")
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    good_code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    # Two invalid redeems from addrB arm the backoff lock (threshold 1).
    replies = []
    for index in range(2):
        mid = await intake_module.accept(
            "twilio",
            "+15550009999",
            "+2000",
            "+2000",
            "LINK-QQQQQQQQ",
            f"PID-I{index}",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()
        replies.append(await answer_of(mid))

    # Now redeem the GENUINELY VALID code while locked: refused with the SAME uniform reply...
    locked_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        good_code,
        "PID-G",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    locked_reply = await answer_of(locked_mid)
    assert locked_reply == built_in_text("pairing_code_invalid")
    assert set(replies) == {built_in_text("pairing_code_invalid")}  # no oracle: every reply identical

    # ...and the valid code was NOT consumed — the lock refused before the code store.
    assert ConversationsSettings().keyspace.pair_code_key(hash_api_key(good_code)) in conversations_env._strings


async def test_a_code_sent_back_in_its_own_conversation_stays_open_and_counts_no_attempt(
    conversations_env, monkeypatch
):
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "1")
    seed_target_config(conversations_env)
    route = pairing_channel_route()
    code = await mint_via_link(monkeypatch, conversations_env, route, address="+1000", provider="PID-A")
    wire_pairing(monkeypatch, FakeManager(route), FakeChannel())

    async def say(address: str, text: str, provider: str) -> str:
        mid = await intake_module.accept(
            "twilio",
            route.our_identity,
            address,
            address,
            text,
            provider,
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()
        return await answer_of(mid)

    # One guess counted: the refusals below neither lock the source nor clear its count.
    assert await say("+1000", "LINK-QQQQQQQQ", "PID-0") == built_in_text("pairing_code_invalid")
    for index in range(3):
        assert await say("+1000", f"here: {code}", f"PID-O{index}") == (
            "This code was sent to you here. Send it from your other conversation to link the two."
        )
    assert await say("+1000", "LINK-QQQQQQQQ", "PID-1") == built_in_text("pairing_code_invalid")
    assert await say("+1000", code, "PID-L") == built_in_text("pairing_code_invalid")  # locked by the second guess

    assert await say("+2000", code, "PID-B") == built_in_text("pairing_linked")


async def test_api_redeem_throttle_keys_on_the_caller_not_the_rotatable_external_user_id(
    conversations_env, monkeypatch
):
    # Bypass regression: the api door's redeem throttle SOURCE is the authenticated
    # ``caller_principal``, NOT the caller-composed ``client_address`` (which embeds the FREE
    # ``external_user_id``). An attacker with ONE principal who supplies a FRESH
    # external_user_id per attempt must NOT get a fresh throttle bucket each time — the lock
    # must arm on the accountable caller. Pre-fix the source keyed on the composed address, so
    # every rotated external_user_id was its own bucket and the lock NEVER armed: this test
    # fails against the pre-fix code (the valid redeem below would succeed and consume the
    # code).
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "2")
    seed_target_config(conversations_env)
    channel_route = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    api_route = pairing_api_route("chat")
    good_code = await mint_via_link(monkeypatch, conversations_env, channel_route, address="+1000", provider="PID-A")
    wire_pairing(monkeypatch, FakeManager(channel_route, api_route))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    # Three invalid redeems from ONE caller "mallory", each under a DIFFERENT external_user_id
    # (one past the threshold of 2 → the lock arms on the caller, if the source is the caller).
    for index in range(3):
        res = await api_door_module.submit_api_message(
            "chat", f"victim-{index}", "LINK-QQQQQQQQ", "mallory", WAIT_TIMEOUT_S, client_connected=_connected
        )
        await _settle()
        assert res.answer is not None
        assert res.answer.answer == built_in_text("pairing_code_invalid")

    # The lock is now ARMED on the caller: a GENUINELY VALID redeem from mallory (under YET
    # another external_user_id) is refused with the SAME uniform reply and does NOT consume
    # the live code — proving external_user_id rotation no longer evades the throttle.
    locked = await api_door_module.submit_api_message(
        "chat", "victim-final", good_code, "mallory", WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()
    assert locked.answer is not None
    assert locked.answer.answer == built_in_text("pairing_code_invalid")
    assert ConversationsSettings().keyspace.pair_code_key(hash_api_key(good_code)) in conversations_env._strings


async def test_first_contact_link_greeting_and_reply_share_one_live_code(conversations_env, monkeypatch):
    # A first-contact /link with a {pairing_code} greeting must mint EXACTLY ONE code: the
    # greeting and the link reply present the SAME code, and it stays LIVE (redeemable). Pre-fix
    # the greeting minted code A and the Link branch minted code B, rotation deleted A, and
    # the greeting showed a now-dead code — so this test fails against the pre-fix code (two
    # distinct codes appear in the one reply).
    seed_target_config(conversations_env, greeting_template="Welcome! Pair with {pairing_code}")
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), FakeChannel())

    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "/link",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await answer_of(mid)

    # Exactly ONE distinct code across the whole reply, present in BOTH the greeting and the
    # link line (greeting is prefixed, then "\n\n", then the link reply).
    codes = set(LINK_CODE_RE.findall(answer))
    assert len(codes) == 1
    (code,) = codes
    greeting_line, link_line = answer.split("\n\n", 1)
    assert greeting_line == f"Welcome! Pair with {code}"
    assert code in link_line

    # The single shown code is LIVE: redeeming it from another conversation links the two.
    redeem = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+3000",
        "+3000",
        code,
        "PID-2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert "linked" in (await answer_of(redeem)).lower()


@pytest.mark.parametrize("text", ["/link", "/unlink", "LINK-ABCD1234"])
async def test_multichannel_off_passes_pairing_syntax_through_as_plain_text(conversations_env, monkeypatch, text):
    # No config row → multichannel OFF (default-false): every pairing form reaches the
    # target verbatim and NO person row is created.
    tools = wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        text,
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert [call["arguments"]["message"] for call in tools.calls] == [text]
    assert (await answer_of(mid)) == f"echo: {text}"
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550001111", address="+2000"
    )
    assert person is None


async def test_config_present_but_multichannel_false_is_also_off(conversations_env, monkeypatch):
    seed_target_config(conversations_env, multichannel=False, greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "/link",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    # No greeting, no code, plain passthrough.
    assert (await answer_of(mid)) == "echo: /link"


async def test_redelivery_of_a_redeem_does_not_double_redeem(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    first = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-DUP",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    # A provider redelivery (same provider_message_id) returns the prior id, runs no 2nd turn.
    second = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-DUP",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert first == second
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


async def test_a_detached_address_is_not_re_greeted_on_its_next_message(conversations_env, monkeypatch):
    # A detached address gets a fresh provisional row at detach time, so its NEXT inbound is
    # not a row creation and is not greeted — created=False at the TURN level, not just store.
    seed_target_config(conversations_env, greeting_template="Welcome!")
    route_a = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_channel_route(route_name="line-b", our_identity="+15550009999")
    code = await mint_via_link(monkeypatch, conversations_env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)
    await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "/unlink",
        "PID-U",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    nxt = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "hi",
        "PID-N",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert (await answer_of(nxt)) == "echo: hi"  # no "Welcome!" prefix


async def test_a_rate_shed_first_contact_creates_no_person_row(conversations_env, monkeypatch):
    # A shed message writes no person row: the greeting fires on the first ADMITTED message,
    # never a shed one (a shed first contact consumes nothing).
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    seed_target_config(conversations_env, greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())

    # addr-A drains the shared cap bucket; addr-B's FIRST message shares it and is shed.
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "visitor-a",
        "net-bucket",
        "hi",
        "PID-A",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed = await intake_module.accept(
        "twilio",
        "+15550001111",
        "visitor-b",
        "net-bucket",
        "hi",
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    shed_record = await _store().get_record(shed)
    assert shed_record is not None
    assert shed_record.answer == built_in_text("slow_down")
    # No person row for the shed first contact.
    person = await person_store().get_person(
        ASSISTANT_TARGET, door="channel:twilio", our_identity="+15550001111", address="visitor-b"
    )
    assert person is None


async def test_greeting_due_first_contact_with_a_silent_tool_outcome_delivers_the_greeting_only(
    conversations_env, monkeypatch
):
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route()), channel)
    _wire_tool(monkeypatch, lambda kw: None)  # a silent tool outcome

    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    # The silent outcome became an answered greeting-only reply — a greeting is never dropped.
    assert record.answer_status == "answered"
    assert record.answer == "Welcome!"
    assert [n.message for n in channel.sends] == ["Welcome!"]


async def test_greeting_due_first_contact_with_an_error_outcome_keeps_the_greeting(conversations_env, monkeypatch):
    seed_target_config(conversations_env, greeting_template="Welcome!")

    def _boom(_kwargs: dict) -> str:
        raise RuntimeError("tool blew up")

    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel(), tool=_boom)
    mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    record = await _store().get_record(mid)
    assert record is not None
    assert record.answer_status == "error"
    assert record.answer == f"Welcome!\n\n{built_in_text('error')}"
    assert [p.message for p in record.answer_parts or []] == ["Welcome!", built_in_text("error")]
    assert record.error is not None
    assert "tool blew up" in record.error
    assert await _store().read_owed_greeting(record.thread_id) is None


async def test_an_owed_greeting_rides_ahead_of_a_failed_outcome_as_a_leading_part(conversations_env, monkeypatch):
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())
    await _store().record_owed_greeting(
        "bridge:line:+2000", "Welcome!", carries_pair_code=False, route=pairing_channel_route()
    )
    failed = outcome_module._FailedOutcome(error="detail", reply=None)

    outcome, burn = await pairing_module._deliver_with_owed_greeting("bridge:line:+2000", failed)

    assert outcome == outcome_module._FailedOutcome(
        error="detail", reply=None, leading_parts=(outcome_module._text_part("Welcome!"),)
    )
    assert burn == "bridge:line:+2000"


# -------------------------------------------------- first-contact greeting carry
#
# A first-contact greeting is minted the moment the person is created, but the turn that mints it
# can be superseded (a cooperative yield) or cancelled (the overlap watcher) before it delivers.
# The rendered greeting is parked as owed on the thread and burned by the first turn that delivers
# a reply, so a greeting once due is never dropped. accept is also the inbound-answer bridge arm's
# seam, so the accept-driven cases below cover the channel and bridge doors together.

_OUR = "+15550001111"
_ADDR = "+2000"


class _YieldingTool:
    """A tool that yields (raises TurnSupersededError) on its first call and replies after."""

    def __init__(self, reply: str = "ok") -> None:
        self.calls = 0
        self._reply = reply

    def __call__(self, kwargs: dict) -> str:
        self.calls += 1
        if self.calls == 1:
            raise TurnSupersededError("newer-1")
        return self._reply


class _BlockingAssistant(DeclaresNoRunKind):
    """An ``assistant`` tool registry whose dispatch blocks until released — so the overlap watcher can cancel its
    first turn while a newer message is accepted."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        self.entered.set()
        await park_until(self.release)
        return f"echo: {arguments['message']}"


def _cancel_route(route_name: str = "line-a", our_identity: str = _OUR) -> ConversationRoute:
    return pairing_channel_route(route_name=route_name, our_identity=our_identity).model_copy(
        update={"overlap": OverlapPolicy(running="cancel")}
    )


def _tool_api_route(route_name: str = "chat") -> ConversationRoute:
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="tool",
        target_name="pinger",
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
    )


async def test_a_greeting_carries_to_the_successor_when_the_first_turn_yields(conversations_env, monkeypatch):
    # The channel/bridge door: a first-contact turn yields before it delivers, so its owed greeting
    # rides the next turn that delivers instead of being dropped.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    first = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    r1 = await _store().get_record(first)
    assert r1 is not None
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED  # yielded: the greeting was not delivered

    second = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await answer_of(second)) == "Welcome!\n\nok"


async def test_a_greeting_carries_to_the_successor_when_the_first_turn_is_cancelled(conversations_env, monkeypatch):
    # The overlap watcher cancels a first-contact turn in favour of a newer message; the owed
    # greeting rides the surviving successor turn.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    seed_target_config(conversations_env, greeting_template="Welcome!")
    agent = _BlockingAssistant()
    wire_pairing(monkeypatch, FakeManager(_cancel_route()), FakeChannel())
    monkeypatch.setattr(accessors_module, "_tools", lambda: agent)

    first = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "one", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await asyncio.wait_for(agent.entered.wait(), WAIT_TIMEOUT_S)  # the first turn is running (and blocking)
    second = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "two", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await poll_until(lambda: record_is(first, DeliveryStatus.SUPERSEDED))
    agent.release.set()  # let the surviving second turn deliver
    await _settle()

    r1 = await _store().get_record(first)
    assert r1 is not None
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    # The greeting rode the successor turn, not the cancelled first one.
    assert (await answer_of(second)) == "Welcome!\n\necho: two"


async def test_a_greeting_carries_to_the_successor_on_the_api_door(conversations_env, monkeypatch):
    # The api door owes and carries a first-contact greeting the same way: a yielded first turn
    # leaves it owed, the next delivering turn prepends it.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(_tool_api_route()))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, _YieldingTool())

    first = await api_door_module.submit_api_message("chat", "user-7", "hi", "alice", 5, client_connected=_connected)
    await _settle()
    r1 = await _store().get_record(first.message_id)
    assert r1 is not None
    assert r1.answer_status == "superseded"  # yielded: the greeting was not delivered

    second = await api_door_module.submit_api_message(
        "chat", "user-7", "again", "alice", 5, client_connected=_connected
    )
    await _settle()
    r2 = await _store().get_record(second.message_id)
    assert r2 is not None
    assert r2.answer == "Welcome!\n\nok"


async def test_the_owed_greeting_is_consumed_exactly_once(conversations_env, monkeypatch):
    # Only the FIRST delivering successor prepends the greeting; a later turn finds none owed.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # yields, owes the greeting
    await _settle()
    second = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    third = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "more", "PID-3", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert (await answer_of(second)) == "Welcome!\n\nok"  # consumed here
    assert (await answer_of(third)) == "ok"  # nothing left owed


async def test_no_greeting_is_owed_when_none_is_due(conversations_env, monkeypatch):
    # A first-contact turn on a target with NO greeting template owes nothing, so a yielded first
    # turn leaves the successor with a plain reply — no phantom prefix.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger", greeting_template=None)
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # yields, owes nothing
    await _settle()
    second = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await answer_of(second)) == "ok"
    # No owed-greeting key was ever written for the thread.
    assert (
        ConversationsSettings().keyspace.owed_greeting_key("bridge:tool-line:+2000") not in conversations_env._strings
    )


async def test_the_owed_greeting_is_read_from_the_shared_store_cross_worker(conversations_env, monkeypatch):
    # The owed greeting lives in the shared record redis, so a greeting a SIBLING worker parked
    # (written directly here) is consumed by this worker's next delivering turn — the cross-worker
    # carry.
    seed_target_config(conversations_env, greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())

    # A first-contact turn delivers and consumes its own greeting; the person now exists.
    await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    # A sibling worker's superseded first-contact turn parked an owed greeting on the thread.
    thread_id = "bridge:line-a:+2000"
    conversations_env._strings[ConversationsSettings().keyspace.owed_greeting_key(thread_id)] = "Carried!"

    # This worker's next turn (past first contact) reads and burns it from the shared store.
    nxt = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await answer_of(nxt)) == "Carried!\n\necho: again"
    assert (
        ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in conversations_env._strings
    )  # burned once


async def test_a_lost_persist_guard_leaves_the_greeting_owed_for_the_successor(conversations_env, monkeypatch):
    # A first-contact turn's outcome delivers the greeting, but a re-drive resolved its record first
    # (its intake lease lapsed and the sweep adopted it). The guarded persist then loses and raises,
    # and because the greeting was only READ — never burned — it stays owed and rides the next
    # delivering turn instead of being dropped.
    from tai42_skeleton.conversations.turn import target as target_module

    seed_target_config(conversations_env, greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())

    raised: list[RuntimeError] = []
    real_persist = target_module._persist_completed
    resolved_elsewhere = {"done": False}

    async def _resolve_elsewhere_then_persist(completed, message_id, *, route, owed_greeting_thread_id=None):
        # The first turn that would deliver a greeting: move its record out of intake first, exactly
        # as a re-drive that resolved it would, so this worker's guarded write loses.
        if owed_greeting_thread_id is not None and not resolved_elsewhere["done"]:
            resolved_elsewhere["done"] = True
            conversations_env._hashes[ConversationsSettings().keyspace.record_key(message_id)]["delivery_status"] = (
                "pending_delivery"
            )
        try:
            return await real_persist(
                completed, message_id, route=route, owed_greeting_thread_id=owed_greeting_thread_id
            )
        except RuntimeError as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(target_module, "_persist_completed", _resolve_elsewhere_then_persist)

    thread_id = "bridge:line-a:+2000"
    await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # first contact; owes "Welcome!"
    await _settle()

    assert len(raised) == 1  # the persist lost its guard and raised loudly
    assert "no longer at intake" in str(raised[0])
    # The greeting was read, never burned, so it is still owed on the thread.
    assert conversations_env._strings[ConversationsSettings().keyspace.owed_greeting_key(thread_id)] == "Welcome!"

    # The next delivering turn prepends and burns it — a greeting once due is never dropped.
    second = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await answer_of(second)) == "Welcome!\n\necho: again"
    assert ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in conversations_env._strings


async def test_the_owed_greeting_is_burned_after_the_persist(conversations_env, monkeypatch):
    # Order is the guarantee: the burn (DEL) runs only AFTER the record's guarded persist, so a
    # persist that loses its guard never reaches the burn and the greeting stays owed.
    seed_target_config(conversations_env, greeting_template="Welcome!")
    wire_pairing(monkeypatch, FakeManager(pairing_channel_route()), FakeChannel())

    thread_id = "bridge:line-a:+2000"
    order: list[str] = []
    real_complete = ConversationRecordStore.complete_turn
    real_burn = ConversationRecordStore.burn_owed_greeting

    async def _recording_complete(self, completed):
        order.append("complete_turn")
        return await real_complete(self, completed)

    async def _recording_burn(self, tid):
        order.append("burn_owed_greeting")
        return await real_burn(self, tid)

    monkeypatch.setattr(ConversationRecordStore, "complete_turn", _recording_complete)
    monkeypatch.setattr(ConversationRecordStore, "burn_owed_greeting", _recording_burn)

    first = await intake_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # first contact; delivers greeting
    await _settle()

    assert order == ["complete_turn", "burn_owed_greeting"]  # burned after the persist, not before
    assert (await answer_of(first)) == "Welcome!\n\necho: hi"
    assert ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in conversations_env._strings


async def test_a_carried_greeting_code_is_still_live_and_redeemable(conversations_env, monkeypatch):
    # A first-contact greeting that carries a {pairing_code} is minted on a turn that yields before it
    # delivers. The successor turn delivers the greeting with the SAME rendered code, and that code is
    # still live: another conversation redeems it and the two link.
    seed_target_config(
        conversations_env, target_kind="tool", target_name="pinger", greeting_template="Pair with {pairing_code}"
    )
    route_a = pairing_tool_route(route_name="line-a", our_identity="+15550001111")
    route_b = pairing_tool_route(route_name="line-b", our_identity="+15550009999")
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    # addrA's first-contact turn yields, leaving the code-bearing greeting owed on the thread.
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        "hi",
        "PID-1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    # The successor turn delivers the greeting, carrying the SAME rendered code.
    second = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        "again",
        "PID-2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await answer_of(second)
    assert answer.startswith("Pair with LINK-")
    match = LINK_CODE_RE.search(answer)
    assert match is not None, answer
    code = match.group(0)

    # The carried code is still live: addrB redeems it and the two conversations link.
    redeem_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert "linked" in (await answer_of(redeem_mid)).lower()
    person = await person_store().get_person(
        TOOL_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


# === the route's own pairing replies (reply_texts) ===========================

_ROUTE_PAIRING_TEXTS = reply_texts_in(
    "es",
    pairing_linked="Listo, conversaciones unidas.",
    pairing_unlinked="Listo, ya no están unidas.",
    pairing_not_linked="No hay nada que separar.",
    pairing_code_invalid="Ese código no sirve.",
    pairing_code_own_conversation="Envíalo desde la otra conversación.",
    pairing_code="Tu código es {pairing_code}, válido hasta {expires_at}.",
)


def _worded_route(route_name: str, our_identity: str) -> ConversationRoute:
    return pairing_channel_route(route_name=route_name, our_identity=our_identity).model_copy(
        update={"reply_texts": _ROUTE_PAIRING_TEXTS, "locale": "es"}
    )


async def test_each_pairing_reply_draws_the_route_words(conversations_env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "1")
    seed_target_config(conversations_env)
    route_a = _worded_route("line-a", "+15550001111")
    route_b = _worded_route("line-b", "+15550009999")
    channel = FakeChannel()
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), channel)

    # /link renders the route's template with the code and its ISO-8601 expiry.
    link_mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        "/link",
        "PID-A",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    link_answer = await answer_of(link_mid)
    match = re.fullmatch(r"Tu código es (LINK-[A-Z0-9]{8}), válido hasta (\S+)\.", link_answer)
    assert match is not None, link_answer
    code, expiry = match.groups()
    assert datetime.fromisoformat(expiry).tzinfo is not None

    # The code sent back where it was minted.
    own = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        code,
        "PID-O",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(own) == "Envíalo desde la otra conversación."

    # /unlink on an address linked to nothing.
    not_linked = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "/unlink",
        "PID-N",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(not_linked) == "No hay nada que separar."

    # A redeem of a valid code links the two.
    linked = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-B",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(linked) == "Listo, conversaciones unidas."

    # /unlink detaches it.
    unlinked = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "/unlink",
        "PID-U",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(unlinked) == "Listo, ya no están unidas."

    # An invalid code, and then a locked source, both draw the route's refusal.
    invalid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+3000",
        "+3000",
        "LINK-QQQQQQQQ",
        "PID-I",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(invalid) == "Ese código no sirve."
    locked = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+3000",
        "+3000",
        "LINK-WWWWWWWW",
        "PID-L",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    assert await answer_of(locked) == "Ese código no sirve."
