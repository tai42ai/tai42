"""The pairing tool payload: the person id/addresses and thread key a linked person surfaces,
over the channel and api doors, plus the agent-turn drain outcomes."""

from __future__ import annotations

import asyncio

from tai42_contract.agent.events import InterruptFinal, StructuredFinal, SuspendedFinal
from tai42_contract.conversations import (
    ApiConversationRoute,
)
from tai42_contract.template import TemplatedText
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import keys as keys_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import pairing as pairing_module
from tai42_skeleton.conversations.turn import record as turn_record_module

from .conftest import (
    NO_REPLY_WINDOW,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _connected,
    _EchoInput,
    _settle,
    _store,
    _wire_tool,
)
from .pairing_harness import (
    AGENT_TARGET,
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
    await turn_module.accept(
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
    await turn_module.accept(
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
    await turn_module.accept(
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
    await turn_module.accept(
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
    solo_mid = await turn_module.accept(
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
    link_mid = await turn_module.accept(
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
    await turn_module.accept(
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
    next_mid = await turn_module.accept(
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
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    client_address = keys_module._api_client_address("alice", "u7")
    await turn_module.submit_api_message("tool-api", "u7", "hi", "alice", 5, client_connected=_connected)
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
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    # The redeem submit's OWN response carries the PRE-merge route key (fixed at accept).
    redeem = await turn_module.submit_api_message("chat", "u7", code, "alice", 5, client_connected=_connected)
    await _settle()
    assert redeem.thread_id == "bridge:chat:alice/u7"
    assert redeem.answer is not None
    assert "linked" in (redeem.answer.answer or "").lower()

    person = await person_store().get_person(
        AGENT_TARGET, door="api:conversations-messages", our_identity=None, address="alice/u7"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "alice/u7"}
    assert {a.door for a in person.addresses} == {"channel:twilio", "api:conversations-messages"}

    # The NEXT submit RETURNS the person thread key — the discovery vehicle at the door.
    nxt = await turn_module.submit_api_message("chat", "u7", "hi", "alice", 5, client_connected=_connected)
    await _settle()
    assert nxt.thread_id == f"bridge:@person:{person.person_id}"


async def test_api_door_concurrent_double_redeem_has_exactly_one_winner(conversations_env, monkeypatch):
    seed_target_config(conversations_env)
    channel_route = pairing_channel_route(route_name="line-a", our_identity="+15550001111")
    api_route = pairing_api_route("chat")
    code = await mint_via_link(monkeypatch, conversations_env, channel_route, address="+1000", provider="PID-A")
    wire_pairing(monkeypatch, FakeManager(channel_route, api_route))
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    # Two callers redeem the SAME code at once: the atomic GETDEL admits exactly one winner
    # (the api door has no claim_inbound dedupe of its own).
    first, second = await asyncio.gather(
        turn_module.submit_api_message("chat", "u-a", code, "alice", 5, client_connected=_connected),
        turn_module.submit_api_message("chat", "u-b", code, "bob", 5, client_connected=_connected),
    )
    await _settle()
    answers = sorted(
        (r.answer.answer or "") for r in (first, second) if r.answer is not None and r.answer.answer is not None
    )
    linked = [a for a in answers if "linked" in a.lower()]
    invalid = [a for a in answers if a == pairing_module._INVALID_CODE_TEXT]
    assert len(linked) == 1
    assert len(invalid) == 1


class _StreamAgent(MemorylessTestAgent):
    """An agent whose ``astream`` yields exactly the events a test hands it — so the drain's
    structured/interrupt/empty branches are exercised directly."""

    tool_name = "stream"
    ToolInput = _EchoInput

    def __init__(self, *events) -> None:
        self._events = events

    async def run(
        self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs
    ):  # pragma: no cover
        raise NotImplementedError  # astream is overridden, so run is never reached

    async def astream(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        for event in self._events:
            yield event


def _answered(outcome) -> str:
    """Assert an answered outcome and return its joined answer text."""
    assert isinstance(outcome, outcome_module._ResolvedOutcome), outcome
    return outcome.answer


def _failed(outcome) -> str:
    """Assert a failed outcome the target gave no reply for and return its internal detail."""
    assert isinstance(outcome, outcome_module._FailedOutcome), outcome
    assert outcome.reply is None
    return outcome.error


def _agent_turn_args(route, thread_id="bridge:x:y"):
    """The ``record``/``batch``/``reply_window`` an agent turn needs, for the drain tests that drive it directly."""
    from tai42_skeleton.conversations.models import DeliveryStatus

    record = turn_record_module._new_record(
        route=route,
        message_id="m-a",
        thread_id=thread_id,
        client_address="+client",
        # The api door requires a caller principal; the channel door carries none.
        caller_principal="caller-1" if route.door == "api:conversations-messages" else None,
        provider_message_id="PID1",
        inbound_text="hi",
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    return {
        "record": record,
        "batch": overlap_module.Batch(lead=record, members=[record]),
        "reply_window": NO_REPLY_WINDOW,
    }


async def test_agent_drain_serializes_structured_finals(conversations_env, monkeypatch):
    route = pairing_api_route()
    cases = {
        "raw string": StructuredFinal(data="raw string"),  # str passes through
        '{"ok": true}': StructuredFinal(data={"ok": True}),  # json.dumps default
        '{"user_message":"m"}': StructuredFinal(data=_EchoInput(user_message="m")),  # model_dump_json
    }
    for expected, event in cases.items():
        monkeypatch.setattr(accessors_module, "_agent_registry", lambda event=event: {"assistant": _StreamAgent(event)})
        answer = _answered(
            await agent_turn_module._run_agent_turn(route, "hi", "bridge:x:y", "+client", **_agent_turn_args(route))
        )
        assert answer == expected


async def test_agent_drain_raises_on_an_interrupt_becoming_an_error_outcome(conversations_env, monkeypatch):
    route = pairing_api_route()
    agent = _StreamAgent(InterruptFinal(interrupt_id="i1", payload={"q": "?"}, reason="needs input"))
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"assistant": agent})
    error = _failed(
        await agent_turn_module._run_agent_turn(route, "hi", "bridge:x:y", "+client", **_agent_turn_args(route))
    )
    assert "interrupt" in error


async def test_agent_drain_async_park_is_a_silent_outcome(conversations_env, monkeypatch):
    # The conversation door binds a completion tool around the turn, so an async ask
    # PARKS: the turn produces no reply now (a silent outcome) and the resumed answer is
    # delivered out of band by the completion continuation.
    route = pairing_api_route()
    agent = _StreamAgent(SuspendedFinal(interaction_ids=["i1"], thread_id="t"))
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"assistant": agent})
    outcome = await agent_turn_module._run_agent_turn(route, "hi", "bridge:x:y", "+client", **_agent_turn_args(route))
    assert isinstance(outcome, outcome_module._SilentOutcome)


async def test_agent_drain_empty_stream_is_an_empty_answer_error(conversations_env, monkeypatch):
    route = pairing_api_route()
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"assistant": _StreamAgent()})  # no events
    error = _failed(
        await agent_turn_module._run_agent_turn(route, "hi", "bridge:x:y", "+client", **_agent_turn_args(route))
    )
    assert error == "agent produced an empty answer"


async def test_agent_turn_for_an_unregistered_agent_is_an_error(conversations_env, monkeypatch):
    route = pairing_api_route()
    monkeypatch.setattr(accessors_module, "_agent_registry", dict)
    error = _failed(
        await agent_turn_module._run_agent_turn(route, "hi", "bridge:x:y", "+client", **_agent_turn_args(route))
    )
    assert "not registered" in error
