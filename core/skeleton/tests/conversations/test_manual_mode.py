"""Manual-mode inbound: the target turn is suppressed, an agent target has the inbound
appended to its checkpoint, a tool target has nothing appended, no turn runs, and the record
terminalises silent (channel door) or delivers the silent marker (api door). An append that
fails is a loud error outcome. Pairing turns stay live under manual mode.
"""

from __future__ import annotations

import pytest
from tai42_contract.agent import Agent
from tai42_contract.conversations import (
    ChannelConversationRoute,
    TargetConversationConfig,
)
from tai42_contract.template import TemplatedText
from tai42_kit.clients.testing import client_ctx_yielding
from tests.agent._memoryless import MemorylessTestAgent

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
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import target as target_module

from .._fakes.ownership_check import admit_every_use
from .conftest import (
    EchoAgent,
    FakeChannel,
    FakeManager,
    ThreadAppendingAgent,
    _api_route,
    _channel_route,
    _connected,
    _EchoInput,
    _fake_bind,
    _FakeApp,
    _settle,
    _store,
    create_record,
)
from .fake_record_redis import FakeRecordRedis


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
        monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(fake))
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)

    async def _allow(identity, agent_name, **kwargs):
        return None

    monkeypatch.setattr(agent_turn_module, "authorize_execution_agent_run", _allow)
    return fake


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


async def test_manual_channel_agent_appends_the_inbound_and_runs_no_turn(env, monkeypatch):
    agent = ThreadAppendingAgent()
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

    # No agent turn ran; the inbound was appended as a user message to the thread's memory.
    assert agent.calls == []
    assert agent.appended == [("bridge:line:+15550002222", [{"role": "user", "content": "help"}])]
    # The record is terminal silent and nothing was sent on the channel.
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.origin == "client"
    assert channel.sends == []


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
    # ABC default) has no thread memory to feed, so its manual-mode inbound records silently —
    # no append is attempted (the ABC default would raise), and there is NO error outcome.
    agent = EchoAgent()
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

    assert agent.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.answer_status is None
    assert record.error is None
    assert channel.sends == []


async def test_person_thread_manual_fold_to_a_memoryless_target_records_silent_not_error(env, monkeypatch):
    # A LINKED person's aggregated thread folds to manual when ANY spanned route defaults
    # manual. Reaching the route's MEMORYLESS agent target that way records silent — no append
    # (it cannot serve one), no error.
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p9",
        target_kind="agent",
        target_name="echo",
        created_at=datetime.now(UTC),
        addresses=[
            PersonAddress(
                door="channel:twilio",
                routes=["line"],
                our_identity="+15550001111",
                address="+1000",
                linked_at=datetime.now(UTC),
            ),
            PersonAddress(
                door="channel:whatsapp",
                routes=["line-b"],
                our_identity="+15550003333",
                address="+2000",
                linked_at=datetime.now(UTC),
            ),
        ],
    )

    env.seed_person(person)

    line_b = ChannelConversationRoute(
        owner="svc",
        route_name="line-b",
        door="channel:whatsapp",
        target_kind="agent",
        target_name="echo",
        runs_as="svc",
        our_identity="+15550003333",
        initial_mode="manual",
        runs_as_fingerprint="fp-1",
    )
    agent = EchoAgent()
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
    assert agent.calls == []
    stored = await _store().get_record("pm1")
    assert stored is not None
    assert stored.delivery_status is DeliveryStatus.SILENT
    assert stored.error is None


async def test_manual_mode_via_a_thread_override_over_an_agent_default_route(env, monkeypatch):
    agent = ThreadAppendingAgent()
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

    assert agent.calls == []
    assert len(agent.appended) == 1
    assert channel.sends == []


async def test_agent_default_route_still_runs_the_turn(env, monkeypatch):
    # The default is agent mode: the turn runs and answers.
    agent = ThreadAppendingAgent()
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

    assert agent.calls == [("help", "bridge:line:+15550002222")]
    assert agent.appended == []
    assert channel.sends[0].message == "echo: help"


async def test_manual_channel_append_failure_is_a_loud_error_outcome(env, monkeypatch):
    agent = ThreadAppendingAgent(append_fails=True)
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

    # An append that fails is never a silent drop: the record takes the error outcome and the
    # client-safe error text is delivered.
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert "manual-mode append error" in (record.error or "")
    assert len(channel.sends) == 1


# -- api door ----------------------------------------------------------------


async def test_manual_api_agent_delivers_the_silent_marker(env, monkeypatch):
    agent = ThreadAppendingAgent()
    _wire(monkeypatch, FakeManager(_api_route(initial_mode="manual")), agent)

    result = await turn_module.submit_api_message(
        "chat", "u1", "help", "caller-1", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    # The sync-wait returns the silent marker (no answer text), the turn never ran, and the
    # inbound was appended to the thread's memory.
    assert result.answer is not None
    assert result.answer.status == "silent"
    assert result.answer.answer is None
    assert agent.calls == []
    assert agent.appended == [(result.thread_id, [{"role": "user", "content": "help"}])]


# -- pairing stays live ------------------------------------------------------


async def test_manual_mode_keeps_a_pairing_turn_live(env, monkeypatch):
    # A /link on a multichannel target still mints a code and replies, even in manual mode:
    # pairing is a platform control turn, dispatched on its own path, never the target turn.
    agent = ThreadAppendingAgent()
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
    assert agent.calls == []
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
