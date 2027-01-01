"""The pairing tool payload: the person id/addresses and thread key a linked person surfaces,
over the channel and api doors."""

from __future__ import annotations

import asyncio

from tai42_contract.conversations import (
    ApiConversationRoute,
)
from tai42_contract.template import TemplatedText
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import keys as keys_module

from .conftest import (
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _settle,
    _store,
    _wire_tool,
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


async def test_tool_payload_off_carries_no_person_keys(conversations_env, monkeypatch):
    # Multichannel OFF (no config row): the payload the tool sees carries the base keys plus
    # the generic turn block — no person_id / person_addresses. ``start_expr="."`` echoes
    # the whole payload.
    seen: list[dict] = []
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route(start_expr=".")), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: seen.append(kw) or "pong")
    await intake_module.accept(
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
    assert len(seen) == 1
    assert set(seen[0]) == {"message", "sender", "our_identity", "channel", "route", "thread_id", "turn"}


async def test_tool_payload_on_carries_a_stable_person_id(conversations_env, monkeypatch):
    # Multichannel ON: person_id is present from the FIRST message (the provisional person)
    # and identical on a second message from the same address; sender stays the address.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger")
    seen: list[dict] = []
    wire_pairing(monkeypatch, FakeManager(pairing_tool_route(start_expr=".")), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: seen.append(kw) or "pong")
    await intake_module.accept(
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
    await intake_module.accept(
        "twilio",
        "+15550001111",
        "+2000",
        "+2000",
        "hi again",
        "PID-2",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    person = await person_store().get_person(
        TOOL_TARGET, door="channel:twilio", our_identity="+15550001111", address="+2000"
    )
    assert person is not None
    assert len(seen) == 2
    assert seen[0]["person_id"] == person.person_id
    assert seen[1]["person_id"] == person.person_id
    assert seen[0]["sender"] == "+2000"
    assert seen[0]["person_addresses"] == [a.model_dump(mode="json") for a in person.addresses]


async def test_start_expr_can_read_person_id_and_addresses(conversations_env, monkeypatch):
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger")
    seen: list[dict] = []
    route = pairing_tool_route(start_expr="{who: .person_id, addrs: .person_addresses}")
    wire_pairing(monkeypatch, FakeManager(route), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: seen.append(kw) or "pong")
    await intake_module.accept(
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
    person = await person_store().get_person(
        TOOL_TARGET, door="channel:twilio", our_identity="+15550001111", address="+2000"
    )
    assert person is not None
    assert seen == [{"who": person.person_id, "addrs": [a.model_dump(mode="json") for a in person.addresses]}]


async def test_tool_route_thread_keys_route_then_person_when_linked(conversations_env, monkeypatch):
    # A single-address person keys the ROUTE thread; a linked (>1 address) person keys the
    # aggregated person thread — for a TOOL target exactly as for an agent one.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger")
    route_a = pairing_tool_route(route_name="tool-a", our_identity="+15550001111")
    route_b = pairing_tool_route(route_name="tool-b", our_identity="+15550009999")
    wire_pairing(monkeypatch, FakeManager(route_a, route_b), FakeChannel())
    _wire_tool(monkeypatch, lambda kw: "pong")

    # First contact from a single-address person → the route thread.
    solo_mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        "hi",
        "PID-solo",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    solo_record = await _store().get_record(solo_mid)
    assert solo_record is not None
    assert solo_record.thread_id == "bridge:tool-a:+1000"

    # addrA mints a link code (the pairing turn intercepts before any dispatch).
    link_mid = await intake_module.accept(
        "twilio",
        "+15550001111",
        "+1000",
        "+1000",
        "/link",
        "PID-link",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    match = LINK_CODE_RE.search(await answer_of(link_mid))
    assert match is not None
    code = match.group(0)

    # addrB redeems on route B → the two addresses merge into one person.
    await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        code,
        "PID-redeem",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    person = await person_store().get_person(
        TOOL_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}

    # The NEXT plain message from addrB keys the aggregated person thread.
    next_mid = await intake_module.accept(
        "twilio",
        "+15550009999",
        "+2000",
        "+2000",
        "hi again",
        "PID-next",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    next_record = await _store().get_record(next_mid)
    assert next_record is not None
    assert next_record.thread_id == f"bridge:@person:{person.person_id}"


async def test_tool_payload_on_the_api_door_carries_the_person_and_composed_address(conversations_env, monkeypatch):
    # The api door reaches the tool payload with door="api:conversations-messages", channel/our_identity None, and a
    # composed client_address (percent-encoded principal / end-user id) as the sender.
    seed_target_config(conversations_env, target_kind="tool", target_name="pinger")
    api_tool_route = ApiConversationRoute(
        owner="svc",
        route_name="tool-api",
        door="api:conversations-messages",
        target_kind="tool",
        target_name="pinger",
        start_expr=TemplatedText(content="."),
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
    )
    seen: list[dict] = []
    wire_pairing(monkeypatch, FakeManager(api_tool_route))
    _wire_tool(monkeypatch, lambda kw: seen.append(kw) or "pong")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    client_address = keys_module._api_client_address("alice", "u7")
    await api_door_module.submit_api_message("tool-api", "u7", "hi", "alice", 5, client_connected=_connected)
    await _settle()

    person = await person_store().get_person(
        TOOL_TARGET, door="api:conversations-messages", our_identity=None, address=client_address
    )
    assert person is not None
    assert len(seen) == 1
    assert seen[0]["person_id"] == person.person_id
    assert seen[0]["person_id"]
    assert seen[0]["person_addresses"] == [a.model_dump(mode="json") for a in person.addresses]
    assert len(seen[0]["person_addresses"]) == 1
    assert seen[0]["person_addresses"][0]["door"] == "api:conversations-messages"
    assert seen[0]["person_addresses"][0]["address"] == client_address
    assert seen[0]["sender"] == client_address
    assert seen[0]["channel"] is None
    assert seen[0]["our_identity"] is None


async def test_api_door_join_discovers_the_person_thread_key(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    channel_route = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    api_route = pairing_api_route("chat")
    code = await mint_via_link(monkeypatch, conversations_env, channel_route, address="+1000", provider="PID-A")

    wire_pairing(monkeypatch, FakeManager(channel_route, api_route))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    # The redeem submit's OWN response carries the PRE-merge route key (fixed at accept).
    redeem = await api_door_module.submit_api_message(
        "chat", "u7", code, "alice", WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()
    assert redeem.thread_id == "bridge:chat:alice/u7"
    assert redeem.answer is not None
    assert "linked" in (redeem.answer.answer or "").lower()

    person = await person_store().get_person(
        ASSISTANT_TARGET, door="api:conversations-messages", our_identity=None, address="alice/u7"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "alice/u7"}
    assert {a.door for a in person.addresses} == {"channel:twilio", "api:conversations-messages"}

    # The NEXT submit RETURNS the person thread key — the discovery vehicle at the door.
    nxt = await api_door_module.submit_api_message("chat", "u7", "hi", "alice", 5, client_connected=_connected)
    await _settle()
    assert nxt.thread_id == f"bridge:@person:{person.person_id}"


async def test_api_door_concurrent_double_redeem_has_exactly_one_winner(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    channel_route = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    api_route = pairing_api_route("chat")
    code = await mint_via_link(monkeypatch, conversations_env, channel_route, address="+1000", provider="PID-A")
    wire_pairing(monkeypatch, FakeManager(channel_route, api_route))
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    # Two callers redeem the SAME code at once: the atomic GETDEL admits exactly one winner
    # (the api door has no claim_inbound dedupe of its own).
    first, second = await asyncio.gather(
        api_door_module.submit_api_message("chat", "u-a", code, "alice", WAIT_TIMEOUT_S, client_connected=_connected),
        api_door_module.submit_api_message("chat", "u-b", code, "bob", WAIT_TIMEOUT_S, client_connected=_connected),
    )
    await _settle()
    answers = sorted(
        (r.answer.answer or "") for r in (first, second) if r.answer is not None and r.answer.answer is not None
    )
    linked = [a for a in answers if "linked" in a.lower()]
    invalid = [a for a in answers if a == built_in_text("pairing_code_invalid")]
    assert len(linked) == 1
    assert len(invalid) == 1
