"""The multichannel pairing turn: classification inside accept, link/redeem/unlink, the
first-contact greeting, and the redeem brute-force throttle."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime

import pytest
from pydantic import BaseModel
from tai42_contract.agent import Agent
from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
    ConversationTargetKind,
    OverlapPolicy,
    ReplyTexts,
    TargetConversationConfig,
    TurnSupersededError,
)
from tai42_contract.template import TemplatedText
from tai42_kit.utils import render as door_contract_module
from tai42_kit.utils.data.string_util import hash_api_key
from tests._helpers import AddressingChannel
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.authz.identity import CallerIdentity
from tai42_skeleton.conversations import cache as cache_module
from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import delivery as delivery_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode as mode_module
from tai42_skeleton.conversations import pair_codes as pair_codes_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import redeem_throttle as throttle_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations import thread_lease as thread_lease_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.pair_codes import ConversationPairCodeStore, MintingConversation
from tai42_skeleton.conversations.persons import ConversationPersonStore, PairingTarget
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import pairing as pairing_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module

from .._fakes.ownership_check import admit_every_use
from .conftest import FakeManager, _connected, _settle, rendered_user_message
from .fake_record_redis import FakeRecordRedis, make_record_client_ctx

_CODE_RE = re.compile(r"LINK-[A-Z0-9]{8}")


class _EchoInput(BaseModel):
    user_message: str = ""


class EchoAgent(MemorylessTestAgent):
    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.calls.append((text, thread_id))
        return f"echo: {text}"


class FakeChannel(AddressingChannel):
    # A neutral fixture channel declares its OWN outbound split cap through the generic
    # ``max_message_chars`` seam, read off the channel by the conversation-delivery machine.
    max_message_chars = 1600

    def __init__(self) -> None:
        self.sends: list = []

    async def notify(self, notification):
        self.sends.append(notification)
        return self.outcome(notification, [f"out-{len(self.sends)}"])


class _FakeChannels:
    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel

    def get(self, name: str) -> FakeChannel:
        return self._channel


class _FakeApp:
    def __init__(self, channel: FakeChannel) -> None:
        self.channels = _FakeChannels(channel)


class _FakeTemplateResourceManager:
    async def render_templated_text(self, text: TemplatedText, locale: str | None = None) -> str:
        assert text.content is not None
        return text.content


class _FakeTemplateStorage:
    def __init__(self) -> None:
        self.resource_manager = _FakeTemplateResourceManager()


class _FakeTemplateApp:
    def __init__(self) -> None:
        self.storage = _FakeTemplateStorage()


def _channel_route(route_name: str = "line-a", channel: str = "twilio", our_identity: str = "+15550001111"):
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door=f"channel:{channel}",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
    )


def _api_route(route_name: str = "chat"):
    return ApiConversationRoute(
        owner="svc",
        route_name=route_name,
        door="api:conversations-messages",
        target_kind="agent",
        target_name="assistant",
        runs_as="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        runs_as_fingerprint="fp-1",
    )


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    ctx = make_record_client_ctx(fake)
    for module in (
        records_module,
        ledger_module,
        mode_module,
        persons_module,
        pair_codes_module,
        target_config_module,
        throttle_module,
        thread_lease_module,
        overlap_module,
    ):
        monkeypatch.setattr(module, "client_ctx", ctx)

    @asynccontextmanager
    async def _bind(runs_as, *, bound_fingerprint, door, owner):
        yield CallerIdentity(user_id=runs_as)

    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _bind)

    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)

    async def _allow(identity, agent_name, **kwargs):
        return None

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _allow)
    return fake


def _wire(monkeypatch, manager: FakeManager, channel: FakeChannel | None = None, agent: Agent | None = None) -> None:
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(tool_turn_module, "tai42_app", _FakeTemplateApp())
    monkeypatch.setattr(door_contract_module, "tai42_app", _FakeTemplateApp())
    if channel is not None:
        # The reply's send and the turn's reply-window read resolve the SAME registered channel.
        monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))
        monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"assistant": agent or EchoAgent()})


def _seed_config(
    fake: FakeRecordRedis,
    *,
    target_kind: ConversationTargetKind = "agent",
    target_name: str = "assistant",
    multichannel: bool = True,
    greeting_template: str | None = None,
) -> None:
    config = TargetConversationConfig(
        target_kind=target_kind, target_name=target_name, multichannel=multichannel, greeting_template=greeting_template
    )
    fake.seed_target_config(config)


def _tool_route(
    route_name: str = "tool-line",
    our_identity: str = "+15550001111",
    *,
    start_expr: str | None = None,
):
    return ChannelConversationRoute(
        owner="svc",
        route_name=route_name,
        door="channel:twilio",
        target_kind="tool",
        target_name="pinger",
        start_expr=TemplatedText(content=start_expr) if start_expr is not None else None,
        runs_as="svc",
        our_identity=our_identity,
        runs_as_fingerprint="fp-1",
    )


class _FakeTools:
    def __init__(self, fn) -> None:
        self.fn = fn

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None):
        return self.fn(arguments)


def _wire_tool(monkeypatch, fn) -> None:
    monkeypatch.setattr(accessors_module, "_tools", lambda: _FakeTools(fn))


def _accepting_callback():
    async def _post(url, body, signature, timeout_seconds):
        return 200

    return _post


def _store() -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


def _person_store() -> ConversationPersonStore:
    return ConversationPersonStore(ConversationsSettings())


_TARGET = PairingTarget(target_kind="agent", target_name="assistant")


_TOOL_TARGET = PairingTarget(target_kind="tool", target_name="pinger")


async def _answer_of(message_id: str) -> str:
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer is not None
    return record.answer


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


async def _mint_via_link(monkeypatch, fake, route, *, address="+15550002222", provider="PID-L") -> str:
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route), channel)
    mid = await turn_module.accept(
        "twilio",
        route.our_identity,
        address,
        address,
        "/link",
        provider,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()
    answer = await _answer_of(mid)
    match = _CODE_RE.search(answer)
    assert match is not None, answer
    return match.group(0)


async def test_link_mints_a_code_reply(env, monkeypatch):
    _seed_config(env)
    route = _channel_route()
    code = await _mint_via_link(monkeypatch, env, route)
    assert code.startswith("LINK-")
    # A provisional person was created for the sender, and NO agent turn ran for /link.
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550001111", address="+15550002222"
    )
    assert person is not None


async def test_redeem_across_two_routes_merges_and_switches_the_person_thread(env, monkeypatch):
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")

    # addrA mints on route A.
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")

    # addrB redeems on route B — the redeem turn itself keys the PRE-merge route thread.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)
    redeem_mid = await turn_module.accept(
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
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}

    # The NEXT message from addrB keys the aggregated person thread.
    next_mid = await turn_module.accept(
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


async def test_unlink_detaches_and_returns_to_the_route_thread(env, monkeypatch):
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)
    await turn_module.accept(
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
    unlink_mid = await turn_module.accept(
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
    assert "no longer linked" in (await _answer_of(unlink_mid)).lower()

    solo = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert solo is not None
    assert [a.address for a in solo.addresses] == ["+2000"]

    # Its next message is back on the route thread (and not re-greeted — created=False).
    next_mid = await turn_module.accept(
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


async def test_unlink_on_a_never_linked_address_is_a_loud_answered_reply(env, monkeypatch):
    _seed_config(env)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel)
    mid = await turn_module.accept(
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


async def test_invalid_code_is_an_answered_uniform_reply(env, monkeypatch):
    _seed_config(env)
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())
    mid = await turn_module.accept(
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
    assert record.answer == pairing_module._INVALID_CODE_TEXT


async def test_cross_target_redeem_is_an_answered_refusal(env, monkeypatch):
    _seed_config(env)
    # A code minted on a DIFFERENT target: redeeming it here merges across targets and refuses.
    other = TargetConversationConfig(target_kind="tool", target_name="pinger", multichannel=True)
    env.seed_target_config(other)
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
    agent_route = _channel_route(route_name="line-a", our_identity="+15550001111")

    # Mint on the tool target.
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(tool_route, agent_route), channel)
    tool_mint = await turn_module.accept(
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
    tool_mint_match = _CODE_RE.search(await _answer_of(tool_mint))
    assert tool_mint_match is not None
    code = tool_mint_match.group(0)

    # Redeem it on the AGENT target — cross-target merge is refused, answered.
    mid = await turn_module.accept(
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
    assert record.answer == pairing_module._INVALID_CODE_TEXT


async def test_a_store_fault_mid_redeem_is_a_loud_error_outcome_not_invalid_code(env, monkeypatch):
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    # The merge (an infra round-trip) faults: NOT a pairing domain error, so it must take the
    # standard client-safe ERROR outcome, never masquerade as an invalid code.
    async def _boom(self, a, b):
        raise RuntimeError("redis reset mid-merge")

    monkeypatch.setattr(persons_module.ConversationPersonStore, "merge", _boom)
    mid = await turn_module.accept(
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
    assert record.answer == outcome_module._ERROR_ANSWER_TEXT
    assert record.error is not None
    assert "redis reset" in record.error


async def test_a_store_fault_mid_redeem_uses_the_route_reply_texts_error_when_set(env, monkeypatch):
    # The pairing infra-fault path (turn.py:911) resolves the participant-facing reply through the
    # route: a route carrying ``reply_texts.error`` sends THAT custom notice, while the record's
    # internal ``error`` detail keeps the diagnosable wording.
    spanish = "Lo sentimos, algo salió mal. Inténtalo de nuevo."
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999").model_copy(
        update={"reply_texts": ReplyTexts(error=spanish)}
    )
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    async def _boom(self, a, b):
        raise RuntimeError("redis reset mid-merge")

    monkeypatch.setattr(persons_module.ConversationPersonStore, "merge", _boom)
    mid = await turn_module.accept(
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


async def test_first_contact_greeting_prepends_to_the_answer_once(env, monkeypatch):
    _seed_config(env, greeting_template="Welcome!")
    agent = EchoAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route()), channel, agent=agent)

    first = await turn_module.accept(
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
    assert (await _answer_of(first)) == "Welcome!\n\necho: hi"

    # The SECOND message from the same address is past first contact — no greeting.
    second = await turn_module.accept(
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
    assert (await _answer_of(second)) == "echo: again"


async def test_greeting_with_no_template_and_no_config_does_not_fire(env, monkeypatch):
    _seed_config(env, greeting_template=None)
    agent = EchoAgent()
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=agent)
    mid = await turn_module.accept(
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
    assert (await _answer_of(mid)) == "echo: hi"


async def test_greeting_with_placeholder_mints_a_live_code(env, monkeypatch):
    _seed_config(env, greeting_template="Hi! Pair with {pairing_code}")
    agent = EchoAgent()
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=agent)
    mid = await turn_module.accept(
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
    answer = await _answer_of(mid)
    match = _CODE_RE.search(answer)
    assert match is not None
    # The minted code is live: it redeems from another conversation.
    assert answer.startswith("Hi! Pair with LINK-")


async def test_first_contact_redeem_greets_and_links_in_one_reply(env, monkeypatch):
    # A first admitted message that is itself a redeem greets AND links.
    _seed_config(env, greeting_template="Welcome!")
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    # addrB's FIRST message is the redeem.
    mid = await turn_module.accept(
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
    answer = await _answer_of(mid)
    assert answer.startswith("Welcome!\n\n")
    assert "linked" in answer.lower()


async def test_a_redeem_of_a_tool_minted_code_ensures_the_minting_side(env, monkeypatch):
    # A code whose minting address has no admitted inbound yet: the redeem side still honors
    # it, creating the minting provisional row, and the merge succeeds.
    _seed_config(env)
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    _wire(monkeypatch, FakeManager(route_b), FakeChannel())

    # Mint a code directly for an address that never sent an inbound (as the tool would).
    code, _expires = await ConversationPairCodeStore(ConversationsSettings()).mint(
        MintingConversation(
            target_kind="agent",
            target_name="assistant",
            route_name="line-a",
            door="channel:twilio",
            our_identity="+15550001111",
            address="+1000",
        )
    )
    mid = await turn_module.accept(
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
    assert "linked" in (await _answer_of(mid)).lower()
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


async def test_a_locked_source_does_not_burn_a_valid_code_and_leaks_no_oracle(env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "1")
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    good_code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    # Two invalid redeems from addrB arm the backoff lock (threshold 1).
    replies = []
    for index in range(2):
        mid = await turn_module.accept(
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
        replies.append(await _answer_of(mid))

    # Now redeem the GENUINELY VALID code while locked: refused with the SAME uniform reply...
    locked_mid = await turn_module.accept(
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
    locked_reply = await _answer_of(locked_mid)
    assert locked_reply == pairing_module._INVALID_CODE_TEXT
    assert set(replies) == {pairing_module._INVALID_CODE_TEXT}  # no oracle: every reply identical

    # ...and the valid code was NOT consumed — the lock refused before the code store.
    assert ConversationsSettings().keyspace.pair_code_key(hash_api_key(good_code)) in env._strings


async def test_api_redeem_throttle_keys_on_the_caller_not_the_rotatable_external_user_id(env, monkeypatch):
    # Bypass regression: the api door's redeem throttle SOURCE is the authenticated
    # ``caller_principal``, NOT the caller-composed ``client_address`` (which embeds the FREE
    # ``external_user_id``). An attacker with ONE principal who supplies a FRESH
    # external_user_id per attempt must NOT get a fresh throttle bucket each time — the lock
    # must arm on the accountable caller. Pre-fix the source keyed on the composed address, so
    # every rotated external_user_id was its own bucket and the lock NEVER armed: this test
    # fails against the pre-fix code (the valid redeem below would succeed and consume the
    # code).
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "2")
    _seed_config(env)
    channel_route = _channel_route(route_name="line-a", our_identity="+15550001111")
    api_route = _api_route("chat")
    good_code = await _mint_via_link(monkeypatch, env, channel_route, address="+1000", provider="PID-A")
    _wire(monkeypatch, FakeManager(channel_route, api_route))
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())

    # Three invalid redeems from ONE caller "mallory", each under a DIFFERENT external_user_id
    # (one past the threshold of 2 → the lock arms on the caller, if the source is the caller).
    for index in range(3):
        res = await turn_module.submit_api_message(
            "chat", f"victim-{index}", "LINK-QQQQQQQQ", "mallory", 5, client_connected=_connected
        )
        await _settle()
        assert res.answer is not None
        assert res.answer.answer == pairing_module._INVALID_CODE_TEXT

    # The lock is now ARMED on the caller: a GENUINELY VALID redeem from mallory (under YET
    # another external_user_id) is refused with the SAME uniform reply and does NOT consume
    # the live code — proving external_user_id rotation no longer evades the throttle.
    locked = await turn_module.submit_api_message(
        "chat", "victim-final", good_code, "mallory", 5, client_connected=_connected
    )
    await _settle()
    assert locked.answer is not None
    assert locked.answer.answer == pairing_module._INVALID_CODE_TEXT
    assert ConversationsSettings().keyspace.pair_code_key(hash_api_key(good_code)) in env._strings


async def test_first_contact_link_greeting_and_reply_share_one_live_code(env, monkeypatch):
    # A first-contact /link with a {pairing_code} greeting must mint EXACTLY ONE code: the
    # greeting and the link reply present the SAME code, and it stays LIVE (redeemable). Pre-fix
    # the greeting minted code A and the Link branch minted code B, rotation deleted A, and
    # the greeting showed a now-dead code — so this test fails against the pre-fix code (two
    # distinct codes appear in the one reply).
    _seed_config(env, greeting_template="Welcome! Pair with {pairing_code}")
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    _wire(monkeypatch, FakeManager(route_a, route_b), FakeChannel())

    mid = await turn_module.accept(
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
    answer = await _answer_of(mid)

    # Exactly ONE distinct code across the whole reply, present in BOTH the greeting and the
    # link line (greeting is prefixed, then "\n\n", then the link reply).
    codes = set(_CODE_RE.findall(answer))
    assert len(codes) == 1
    (code,) = codes
    greeting_line, link_line = answer.split("\n\n", 1)
    assert greeting_line == f"Welcome! Pair with {code}"
    assert code in link_line

    # The single shown code is LIVE: redeeming it from another conversation links the two.
    redeem = await turn_module.accept(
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
    assert "linked" in (await _answer_of(redeem)).lower()


@pytest.mark.parametrize("text", ["/link", "/unlink", "LINK-ABCD1234"])
async def test_multichannel_off_passes_pairing_syntax_through_as_plain_text(env, monkeypatch, text):
    # No config row → multichannel OFF (default-false): every pairing form reaches the
    # target agent verbatim and NO person row is created.
    agent = EchoAgent()
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=agent)
    mid = await turn_module.accept(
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
    assert agent.calls == [(text, "bridge:line-a:+2000")]
    assert (await _answer_of(mid)) == f"echo: {text}"
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550001111", address="+2000"
    )
    assert person is None


async def test_config_present_but_multichannel_false_is_also_off(env, monkeypatch):
    _seed_config(env, multichannel=False, greeting_template="Welcome!")
    agent = EchoAgent()
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=agent)
    mid = await turn_module.accept(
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
    assert (await _answer_of(mid)) == "echo: /link"


async def test_redelivery_of_a_redeem_does_not_double_redeem(env, monkeypatch):
    _seed_config(env)
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    first = await turn_module.accept(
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
    second = await turn_module.accept(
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
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


async def test_a_detached_address_is_not_re_greeted_on_its_next_message(env, monkeypatch):
    # A detached address gets a fresh provisional row at detach time, so its NEXT inbound is
    # not a row creation and is not greeted — created=False at the TURN level, not just store.
    _seed_config(env, greeting_template="Welcome!")
    route_a = _channel_route(route_name="line-a", our_identity="+15550001111")
    route_b = _channel_route(route_name="line-b", our_identity="+15550009999")
    code = await _mint_via_link(monkeypatch, env, route_a, address="+1000", provider="PID-A")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)
    await turn_module.accept(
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
    await turn_module.accept(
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

    nxt = await turn_module.accept(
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
    assert (await _answer_of(nxt)) == "echo: hi"  # no "Welcome!" prefix


async def test_a_rate_shed_first_contact_creates_no_person_row(env, monkeypatch):
    # A shed message writes no person row: the greeting fires on the first ADMITTED message,
    # never a shed one (a shed first contact consumes nothing).
    monkeypatch.setenv("CONVERSATIONS_PER_ADDRESS_TURNS_PER_HOUR", "1")
    caps_module._CAPS_CACHE.clear()
    _seed_config(env, greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())

    # addr-A drains the shared cap bucket; addr-B's FIRST message shares it and is shed.
    await turn_module.accept(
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
    shed = await turn_module.accept(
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
    assert shed_record.answer == intake_module._SLOW_DOWN_TEXT
    # No person row for the shed first contact.
    person = await _person_store().get_person(
        _TARGET, door="channel:twilio", our_identity="+15550001111", address="visitor-b"
    )
    assert person is None


async def test_greeting_due_first_contact_with_a_silent_tool_outcome_delivers_the_greeting_only(env, monkeypatch):
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_route()), channel)
    _wire_tool(monkeypatch, lambda kw: None)  # a silent tool outcome

    mid = await turn_module.accept(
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


async def test_greeting_due_first_contact_with_an_error_outcome_keeps_the_greeting(env, monkeypatch):
    _seed_config(env, greeting_template="Welcome!")

    class _BoomAgent(MemorylessTestAgent):
        tool_name = "boom"
        ToolInput = _EchoInput

        async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
            raise RuntimeError("agent blew up")

    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=_BoomAgent())
    mid = await turn_module.accept(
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
    assert record.answer == f"Welcome!\n\n{outcome_module._ERROR_ANSWER_TEXT}"
    assert [p.message for p in record.answer_parts or []] == ["Welcome!", outcome_module._ERROR_ANSWER_TEXT]
    assert record.error is not None
    assert "agent blew up" in record.error
    assert await _store().read_owed_greeting(record.thread_id) is None


async def test_an_owed_greeting_rides_ahead_of_a_failed_outcome_as_a_leading_part(env, monkeypatch):
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel())
    await _store().record_owed_greeting("bridge:line:+2000", "Welcome!", carries_pair_code=False)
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


async def _poll_until(predicate, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within the timeout")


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


class _BlockingAssistant(MemorylessTestAgent):
    """An agent registered as ``assistant`` that blocks until released — so the overlap watcher can
    cancel its first turn while a newer message is accepted."""

    tool_name = "assistant"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        self.entered.set()
        await self.release.wait()
        return f"echo: {rendered_user_message(user_message)}"


def _cancel_agent_route(route_name: str = "line-a", our_identity: str = _OUR) -> ConversationRoute:
    return _channel_route(route_name=route_name, our_identity=our_identity).model_copy(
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


async def test_a_greeting_carries_to_the_successor_when_the_first_turn_yields(env, monkeypatch):
    # The channel/bridge door: a first-contact turn yields before it delivers, so its owed greeting
    # rides the next turn that delivers instead of being dropped.
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    first = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    r1 = await _store().get_record(first)
    assert r1 is not None
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED  # yielded: the greeting was not delivered

    second = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await _answer_of(second)) == "Welcome!\n\nok"


async def test_a_greeting_carries_to_the_successor_when_the_first_turn_is_cancelled(env, monkeypatch):
    # The overlap watcher cancels a first-contact turn in favour of a newer message; the owed
    # greeting rides the surviving successor turn.
    monkeypatch.setenv("CONVERSATIONS_OVERLAP_CANCEL_POLL_SECONDS", "0.02")
    caps_module._CAPS_CACHE.clear()
    _seed_config(env, greeting_template="Welcome!")
    agent = _BlockingAssistant()
    _wire(monkeypatch, FakeManager(_cancel_agent_route()), FakeChannel(), agent=agent)

    first = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "one", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await asyncio.wait_for(agent.entered.wait(), 2)  # the first turn is running (and blocking)
    second = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "two", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _poll_until(lambda: _record_status(first, DeliveryStatus.SUPERSEDED))
    agent.release.set()  # let the surviving second turn deliver
    await _settle()

    r1 = await _store().get_record(first)
    assert r1 is not None
    assert r1.delivery_status is DeliveryStatus.SUPERSEDED
    # The greeting rode the successor turn, not the cancelled first one.
    assert (await _answer_of(second)) == "Welcome!\n\necho: two"


async def _record_status(message_id: str, status: DeliveryStatus) -> bool:
    record = await _store().get_record(message_id)
    return record is not None and record.delivery_status is status


async def test_a_greeting_carries_to_the_successor_on_the_api_door(env, monkeypatch):
    # The api door owes and carries a first-contact greeting the same way: a yielded first turn
    # leaves it owed, the next delivering turn prepends it.
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    monkeypatch.setattr(delivery_module, "_post_callback", _accepting_callback())
    _wire_tool(monkeypatch, _YieldingTool())

    first = await turn_module.submit_api_message("chat", "user-7", "hi", "alice", 5, client_connected=_connected)
    await _settle()
    r1 = await _store().get_record(first.message_id)
    assert r1 is not None
    assert r1.answer_status == "superseded"  # yielded: the greeting was not delivered

    second = await turn_module.submit_api_message("chat", "user-7", "again", "alice", 5, client_connected=_connected)
    await _settle()
    r2 = await _store().get_record(second.message_id)
    assert r2 is not None
    assert r2.answer == "Welcome!\n\nok"


async def test_the_owed_greeting_is_consumed_exactly_once(env, monkeypatch):
    # Only the FIRST delivering successor prepends the greeting; a later turn finds none owed.
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # yields, owes the greeting
    await _settle()
    second = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    third = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "more", "PID-3", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert (await _answer_of(second)) == "Welcome!\n\nok"  # consumed here
    assert (await _answer_of(third)) == "ok"  # nothing left owed


async def test_no_greeting_is_owed_when_none_is_due(env, monkeypatch):
    # A first-contact turn on a target with NO greeting template owes nothing, so a yielded first
    # turn leaves the successor with a plain reply — no phantom prefix.
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template=None)
    _wire(monkeypatch, FakeManager(_tool_route()), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # yields, owes nothing
    await _settle()
    second = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await _answer_of(second)) == "ok"
    # No owed-greeting key was ever written for the thread.
    assert ConversationsSettings().keyspace.owed_greeting_key("bridge:tool-line:+2000") not in env._strings


async def test_the_owed_greeting_is_read_from_the_shared_store_cross_worker(env, monkeypatch):
    # The owed greeting lives in the shared record redis, so a greeting a SIBLING worker parked
    # (written directly here) is consumed by this worker's next delivering turn — the cross-worker
    # carry.
    _seed_config(env, greeting_template="Welcome!")
    agent = EchoAgent()
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=agent)

    # A first-contact turn delivers and consumes its own greeting; the person now exists.
    await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    # A sibling worker's superseded first-contact turn parked an owed greeting on the thread.
    thread_id = "bridge:line-a:+2000"
    env._strings[ConversationsSettings().keyspace.owed_greeting_key(thread_id)] = "Carried!"

    # This worker's next turn (past first contact) reads and burns it from the shared store.
    nxt = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await _answer_of(nxt)) == "Carried!\n\necho: again"
    assert ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in env._strings  # burned once


async def test_a_lost_persist_guard_leaves_the_greeting_owed_for_the_successor(env, monkeypatch):
    # A first-contact turn's outcome delivers the greeting, but a re-drive resolved its record first
    # (its intake lease lapsed and the sweep adopted it). The guarded persist then loses and raises,
    # and because the greeting was only READ — never burned — it stays owed and rides the next
    # delivering turn instead of being dropped.
    from tai42_skeleton.conversations.turn import target as target_module

    _seed_config(env, greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=EchoAgent())

    raised: list[RuntimeError] = []
    real_persist = target_module._persist_completed
    resolved_elsewhere = {"done": False}

    async def _resolve_elsewhere_then_persist(completed, message_id, *, owed_greeting_thread_id=None):
        # The first turn that would deliver a greeting: move its record out of intake first, exactly
        # as a re-drive that resolved it would, so this worker's guarded write loses.
        if owed_greeting_thread_id is not None and not resolved_elsewhere["done"]:
            resolved_elsewhere["done"] = True
            env._hashes[ConversationsSettings().keyspace.record_key(message_id)]["delivery_status"] = "pending_delivery"
        try:
            return await real_persist(completed, message_id, owed_greeting_thread_id=owed_greeting_thread_id)
        except RuntimeError as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(target_module, "_persist_completed", _resolve_elsewhere_then_persist)

    thread_id = "bridge:line-a:+2000"
    await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # first contact; owes "Welcome!"
    await _settle()

    assert len(raised) == 1  # the persist lost its guard and raised loudly
    assert "no longer at intake" in str(raised[0])
    # The greeting was read, never burned, so it is still owed on the thread.
    assert env._strings[ConversationsSettings().keyspace.owed_greeting_key(thread_id)] == "Welcome!"

    # The next delivering turn prepends and burns it — a greeting once due is never dropped.
    second = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "again", "PID-2", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    assert (await _answer_of(second)) == "Welcome!\n\necho: again"
    assert ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in env._strings


async def test_the_owed_greeting_is_burned_after_the_persist(env, monkeypatch):
    # Order is the guarantee: the burn (DEL) runs only AFTER the record's guarded persist, so a
    # persist that loses its guard never reaches the burn and the greeting stays owed.
    _seed_config(env, greeting_template="Welcome!")
    _wire(monkeypatch, FakeManager(_channel_route()), FakeChannel(), agent=EchoAgent())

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

    first = await turn_module.accept(
        "twilio", _OUR, _ADDR, _ADDR, "hi", "PID-1", medium_message_id=None, reply_to_medium_message_id=None
    )  # first contact; delivers greeting
    await _settle()

    assert order == ["complete_turn", "burn_owed_greeting"]  # burned after the persist, not before
    assert (await _answer_of(first)) == "Welcome!\n\necho: hi"
    assert ConversationsSettings().keyspace.owed_greeting_key(thread_id) not in env._strings


async def test_a_carried_greeting_code_is_still_live_and_redeemable(env, monkeypatch):
    # A first-contact greeting that carries a {pairing_code} is minted on a turn that yields before it
    # delivers. The successor turn delivers the greeting with the SAME rendered code, and that code is
    # still live: another conversation redeems it and the two link.
    _seed_config(env, target_kind="tool", target_name="pinger", greeting_template="Pair with {pairing_code}")
    route_a = _tool_route(route_name="line-a", our_identity="+15550001111")
    route_b = _tool_route(route_name="line-b", our_identity="+15550009999")
    _wire(monkeypatch, FakeManager(route_a, route_b), FakeChannel())
    _wire_tool(monkeypatch, _YieldingTool())

    # addrA's first-contact turn yields, leaving the code-bearing greeting owed on the thread.
    await turn_module.accept(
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
    second = await turn_module.accept(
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
    answer = await _answer_of(second)
    assert answer.startswith("Pair with LINK-")
    match = _CODE_RE.search(answer)
    assert match is not None, answer
    code = match.group(0)

    # The carried code is still live: addrB redeems it and the two conversations link.
    redeem_mid = await turn_module.accept(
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
    assert "linked" in (await _answer_of(redeem_mid)).lower()
    person = await _person_store().get_person(
        _TOOL_TARGET, door="channel:twilio", our_identity="+15550009999", address="+2000"
    )
    assert person is not None
    assert {a.address for a in person.addresses} == {"+1000", "+2000"}


# === the route's own pairing replies (reply_texts) ===========================

_ROUTE_PAIRING_TEXTS = ReplyTexts(
    pairing_linked="Listo, conversaciones unidas.",
    pairing_unlinked="Listo, ya no están unidas.",
    pairing_not_linked="No hay nada que separar.",
    pairing_code_invalid="Ese código no sirve.",
    pairing_code="Tu código es {pairing_code}, válido hasta {expires_at}.",
)


def _worded_route(route_name: str, our_identity: str) -> ConversationRoute:
    return _channel_route(route_name=route_name, our_identity=our_identity).model_copy(
        update={"reply_texts": _ROUTE_PAIRING_TEXTS}
    )


async def test_each_pairing_reply_draws_the_route_words(env, monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDEEM_BACKOFF_THRESHOLD", "1")
    _seed_config(env)
    route_a = _worded_route("line-a", "+15550001111")
    route_b = _worded_route("line-b", "+15550009999")
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(route_a, route_b), channel)

    # /link renders the route's template with the code and its ISO-8601 expiry.
    link_mid = await turn_module.accept(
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
    link_answer = await _answer_of(link_mid)
    match = re.fullmatch(r"Tu código es (LINK-[A-Z0-9]{8}), válido hasta (\S+)\.", link_answer)
    assert match is not None, link_answer
    code, expiry = match.groups()
    assert datetime.fromisoformat(expiry).tzinfo is not None

    # /unlink on an address linked to nothing.
    not_linked = await turn_module.accept(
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
    assert await _answer_of(not_linked) == "No hay nada que separar."

    # A redeem of a valid code links the two.
    linked = await turn_module.accept(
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
    assert await _answer_of(linked) == "Listo, conversaciones unidas."

    # /unlink detaches it.
    unlinked = await turn_module.accept(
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
    assert await _answer_of(unlinked) == "Listo, ya no están unidas."

    # An invalid code, and then a locked source, both draw the route's refusal.
    invalid = await turn_module.accept(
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
    assert await _answer_of(invalid) == "Ese código no sirve."
    locked = await turn_module.accept(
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
    assert await _answer_of(locked) == "Ese código no sirve."
