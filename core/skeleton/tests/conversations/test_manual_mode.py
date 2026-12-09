"""Manual-mode inbound: the target turn is suppressed, nothing is appended to any target's
memory, no turn runs, and the record says the target did not run and terminalises silent
(channel door) or delivers the silent marker (api door). The next turn that runs on the thread
appends the manual-period inbound to an agent target's memory once, right before the run; an
append that fails there is a loud error outcome and the target does not run. Pairing turns stay
live under manual mode.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from pydantic import BaseModel
from tai42_contract.agent import Agent
from tai42_contract.conversations import (
    ApiConversationRoute,
    ChannelConversationRoute,
    ConversationRoute,
    TargetConversationConfig,
)
from tai42_contract.template import TemplatedText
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
from tai42_skeleton.conversations.mode import ConversationModeStore
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module

from .conftest import FakeManager, _connected, _settle, create_record, rendered_user_message
from .fake_record_redis import FakeRecordRedis, make_record_client_ctx


class _EchoInput(BaseModel):
    user_message: TemplatedText | None = None


class ManualAgent(MemorylessTestAgent):
    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self, *, append_fails: bool = False) -> None:
        self.runs: list[tuple[str, str | None]] = []
        self.appended: list[tuple[str, list[dict[str, str]]]] = []
        self._append_fails = append_fails

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.runs.append((text, thread_id))
        return f"echo: {text}"

    async def append_thread_messages(self, *, thread_id: str, messages, **kwargs) -> None:
        if self._append_fails:
            raise RuntimeError("checkpoint write refused")
        self.appended.append((thread_id, messages))


class MemorylessAgent(MemorylessTestAgent):
    """An agent that leaves ``append_thread_messages`` the ABC default (raises
    ``NotImplementedError`` if ever called), so it holds no thread memory to feed."""

    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self) -> None:
        self.runs: list[tuple[str, str | None]] = []

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.runs.append((text, thread_id))
        return f"echo: {text}"


class ContextModeAgent(MemorylessTestAgent):
    """An agent that, mid-run, calls the ``set_conversation_mode`` feature body — exercising
    that the turn-scoped bridge context reaches an in-process tool call the agent makes. It
    holds thread memory (implements ``append_thread_messages``), so flipping itself to manual
    is permitted."""

    tool_name = "echo"
    ToolInput = _EchoInput

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        from tai42_skeleton.conversations.mode import set_current_thread_mode

        await set_current_thread_mode("manual")
        return "handing you to a human"

    async def append_thread_messages(self, *, thread_id: str, messages, **kwargs) -> None:
        return None


class FakeChannel(AddressingChannel):
    # A neutral fixture channel declares its OWN outbound split cap through the generic
    # ``max_message_chars`` seam, read off the channel by the conversation-delivery machine.
    max_message_chars = 1600

    def __init__(self) -> None:
        self.sends: list = []

    async def notify(self, notification):
        self.sends.append(notification)
        return self.outcome(notification, [f"out-{len(self.sends)}"])


class _FakeApp:
    def __init__(self, channel: FakeChannel) -> None:
        self.channels = _FakeChannels(channel)


class _FakeChannels:
    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel

    def get(self, name: str) -> FakeChannel:
        return self._channel


def _channel_route(initial_mode: str = "agent", *, target_kind: str = "agent") -> ConversationRoute:
    return ChannelConversationRoute(
        route_name="line",
        door="channel",
        target_kind=target_kind,  # pyright: ignore[reportArgumentType]
        target_name="echo",
        start_expr=None,
        reply_expr=None,
        execution_key="svc",
        channel="twilio",
        our_identity="+15550001111",
        initial_mode=initial_mode,  # pyright: ignore[reportArgumentType]
        execution_key_fingerprint="fp-1",
    )


def _api_route(initial_mode: str = "manual") -> ConversationRoute:
    return ApiConversationRoute(
        route_name="chat",
        door="api",
        target_kind="agent",
        target_name="echo",
        execution_key="svc",
        callback_url="https://cb.example/x",
        callback_secret="sec-1",
        initial_mode=initial_mode,  # pyright: ignore[reportArgumentType]
        execution_key_fingerprint="fp-1",
    )


@asynccontextmanager
async def _fake_bind(execution_key, *, bound_fingerprint):
    yield CallerIdentity(user_id=execution_key)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    for module in (
        records_module,
        ledger_module,
        mode_module,
        persons_module,
        pair_codes_module,
        target_config_module,
        throttle_module,
        thread_lease_module,
    ):
        monkeypatch.setattr(module, "client_ctx", make_record_client_ctx(fake))
    monkeypatch.setattr(agent_turn_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(tool_turn_module, "bind_execution_identity", _fake_bind)

    async def _allow(identity, agent_name, **kwargs):
        return None

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _allow)
    return fake


def _store() -> ConversationRecordStore:
    return ConversationRecordStore(ConversationsSettings())


def _wire(monkeypatch, manager: FakeManager, agent: Agent | None = None, channel: FakeChannel | None = None) -> None:
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(cache_module, "get_conversations_manager", lambda: manager)
    monkeypatch.setattr(delivery_module, "get_conversations_manager", lambda: manager)
    if agent is not None:
        monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": agent})
    if channel is not None:
        # The reply's send and the turn's reply-window read resolve the SAME registered channel.
        monkeypatch.setattr(delivery_module, "tai42_app", _FakeApp(channel))
        monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))


# -- channel door ------------------------------------------------------------


async def test_manual_channel_agent_runs_no_turn_and_appends_nothing(env, monkeypatch):
    agent = ManualAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual")), agent, channel)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # No agent turn ran and nothing reached the thread's memory yet.
    assert agent.runs == []
    assert agent.appended == []
    # The record is terminal silent, says the target did not run, and nothing was sent.
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.origin == "client"
    assert record.target_action == "none"
    assert channel.sends == []


async def _accept(text: str, provider_message_id: str) -> str:
    return await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        text,
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


async def test_the_next_agent_turn_appends_the_manual_period_inbound_once(env, monkeypatch):
    env.seed_route("line")
    agent = ManualAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual")), agent, channel)
    thread_id = "bridge:line:+15550002222"

    await _accept("help", "PID1")
    await _settle()
    await ConversationModeStore(ConversationsSettings()).set_mode(thread_id, "agent")

    # The next turn appends the manual-period inbound right before its run, then runs.
    await _accept("still there?", "PID2")
    await _settle()
    assert agent.appended == [(thread_id, [{"role": "user", "content": "help"}])]
    assert agent.runs == [("still there?", thread_id)]

    # The turn after that has nothing unseen: its predecessor ran and answered.
    await _accept("thanks", "PID3")
    await _settle()
    assert len(agent.appended) == 1
    assert agent.runs[-1] == ("thanks", thread_id)


async def test_the_next_agent_turn_appends_an_operator_message_as_an_assistant_line(env, monkeypatch):
    env.seed_route("line")
    agent = ManualAgent()
    channel = FakeChannel()
    route = _channel_route(initial_mode="manual")
    _wire(monkeypatch, FakeManager(route), agent, channel)
    thread_id = "bridge:line:+15550002222"

    await _accept("help", "PID1")
    await _settle()
    await turn_module.operator_send(
        route=route, thread_id=thread_id, client_address="+15550002222", text="on it", operator_principal="op-1"
    )
    await _settle()
    assert agent.appended == []

    await ConversationModeStore(ConversationsSettings()).set_mode(thread_id, "agent")
    await _accept("thanks", "PID2")
    await _settle()

    # One append, right before the run: the manual-period inbound then the operator's line.
    assert agent.appended == [
        (thread_id, [{"role": "user", "content": "help"}, {"role": "assistant", "content": "on it"}])
    ]
    assert agent.runs == [("thanks", thread_id)]


async def test_manual_channel_tool_appends_nothing_and_dispatches_no_tool(env, monkeypatch):
    dispatched: list = []

    class _Tools:
        async def run_tool(self, key, arguments, *, offload_sync=False, extras=None):
            dispatched.append((key, arguments))
            return "unexpected"

    monkeypatch.setattr(accessors_module, "_tools", lambda: _Tools())
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel=channel)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert dispatched == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []


async def test_manual_channel_memoryless_agent_appends_nothing_and_records_silent(env, monkeypatch):
    # Manual is valid for EVERY target: a memoryless agent (leaves append_thread_messages the
    # ABC default) has no thread memory to feed, so its manual-mode inbound records silently
    # and there is NO error outcome.
    agent = MemorylessAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual")), agent, channel)

    message_id = await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert agent.runs == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status is None
    assert record.error is None
    assert channel.sends == []


async def test_person_thread_manual_fold_to_a_memoryless_target_records_silent_not_error(env, monkeypatch):
    # A LINKED person's aggregated thread folds to manual when ANY spanned route defaults
    # manual. Reaching the route's MEMORYLESS agent target that way records silent, no error.
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p9",
        target_kind="agent",
        target_name="echo",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel",
                routes=["line"],
                channel="twilio",
                our_identity="+15550001111",
                address="+1000",
                linked_at=datetime.now(UTC),
            ),
            PersonAddress(
                door="channel",
                routes=["line-b"],
                channel="whatsapp",
                our_identity="+15550003333",
                address="+2000",
                linked_at=datetime.now(UTC),
            ),
        ],
    )

    env.seed_person(person)

    line_b = ChannelConversationRoute(
        route_name="line-b",
        door="channel",
        target_kind="agent",
        target_name="echo",
        execution_key="svc",
        channel="whatsapp",
        our_identity="+15550003333",
        initial_mode="manual",
        execution_key_fingerprint="fp-1",
    )
    agent = MemorylessAgent()
    manager = FakeManager(_channel_route(initial_mode="agent"), line_b)
    _wire(monkeypatch, manager, agent)
    route = _channel_route(initial_mode="agent")
    person_thread = "bridge:@person:p9"
    intake = record_module._new_record(
        route=route,
        message_id="pm1",
        thread_id=person_thread,
        client_address="+1000",
        caller_principal=None,
        provider_message_id="PID-person",
        inbound_text="help",
        delivery_status=DeliveryStatus.ACCEPTED,
    )
    await create_record(_store(), intake, intake_token="tok")

    completed = await target_module._complete_turn(
        route=route, intake=intake, text="help", batch=overlap_module.Batch(lead=intake, members=[intake])
    )

    # The folded manual mode suppressed the turn; the memoryless target fed nothing and the
    # record is terminal silent, never an error.
    assert completed.delivery_status is DeliveryStatus.SILENT
    assert agent.runs == []
    stored = await _store().get_record("pm1")
    assert stored is not None
    assert stored.delivery_status is DeliveryStatus.SILENT
    assert stored.error is None


async def test_manual_mode_via_a_thread_override_over_an_agent_default_route(env, monkeypatch):
    agent = ManualAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="agent")), agent, channel)
    # The route defaults to agent, but a per-thread override flips this one thread to manual.
    await ConversationModeStore(ConversationsSettings()).set_mode("bridge:line:+15550002222", "manual")

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert agent.runs == []
    assert agent.appended == []
    assert channel.sends == []


async def test_agent_default_route_still_runs_the_turn(env, monkeypatch):
    # The default is agent mode: the turn runs and answers.
    agent = ManualAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="agent")), agent, channel)

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert agent.runs == [("help", "bridge:line:+15550002222")]
    assert agent.appended == []
    assert channel.sends[0].message == "echo: help"


async def test_a_failed_memory_catch_up_is_a_loud_error_outcome_and_the_target_does_not_run(env, monkeypatch):
    env.seed_route("line")
    agent = ManualAgent(append_fails=True)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual")), agent, channel)
    thread_id = "bridge:line:+15550002222"

    await _accept("help", "PID1")
    await _settle()
    await ConversationModeStore(ConversationsSettings()).set_mode(thread_id, "agent")
    message_id = await _accept("still there?", "PID2")
    await _settle()

    # An append that fails is never a silent drop: the record takes the error outcome, says the
    # target did not run, and the client-safe error text is delivered.
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert "memory append failed (RuntimeError)" in (record.error or "")
    assert record.target_action == "none"
    assert agent.runs == []
    assert len(channel.sends) == 1


# -- api door ----------------------------------------------------------------


async def test_manual_api_agent_delivers_the_silent_marker(env, monkeypatch):
    agent = ManualAgent()
    _wire(monkeypatch, FakeManager(_api_route(initial_mode="manual")), agent)

    result = await turn_module.submit_api_message(
        "chat", "u1", "help", "caller-1", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    # The sync-wait returns the silent marker (no answer text), the turn never ran, and nothing
    # reached the thread's memory.
    assert result.answer is not None
    assert result.answer.status == "silent"
    assert result.answer.answer is None
    assert agent.runs == []
    assert agent.appended == []


# -- pairing stays live ------------------------------------------------------


async def test_manual_mode_keeps_a_pairing_turn_live(env, monkeypatch):
    # A /link on a multichannel target still mints a code and replies, even in manual mode:
    # pairing is a platform control turn, dispatched on its own path, never the target turn.
    agent = ManualAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual")), agent, channel)
    # Seed the multichannel config row (the record fake carries no config put Lua).
    env.seed_target_config(TargetConversationConfig(target_kind="agent", target_name="echo", multichannel=True))

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "/link",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    # The pairing reply went out (a code was minted and sent), and the target turn never ran.
    assert agent.runs == []
    assert len(channel.sends) == 1
    assert "pairing code" in channel.sends[0].message.lower()


# -- the in-turn builtin: set_conversation_mode reads the bridge context -----


async def test_agent_calling_set_conversation_mode_flips_the_current_thread(env, monkeypatch):
    # Drive a real agent turn through accept -> _run_agent_turn (which establishes the
    # turn-scoped bridge context) -> the agent's run, which calls the set_conversation_mode
    # feature body. The context propagates in-process to that call, so the mode override lands
    # on the very thread the turn ran on — the agent supplied no identifiers.
    from tai42_skeleton.conversations.mode import ConversationModeStore

    agent = ContextModeAgent()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="agent")), agent, channel)

    await turn_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        "help",
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )
    await _settle()

    assert await ConversationModeStore(ConversationsSettings()).get_mode("bridge:line:+15550002222") == "manual"
    # The agent's own answer still delivered — flipping the mode does not suppress this turn.
    assert channel.sends[0].message == "handing you to a human"
