"""Manual-mode inbound: the target turn is suppressed for every target kind — no tool dispatch, no
session input — and the record terminalises silent (channel door) or delivers the silent marker (api
door). Pairing turns stay live under manual mode.
"""

from __future__ import annotations

import pytest
from tai42_contract.conversations import (
    ChannelConversationRoute,
    TargetConversationConfig,
)
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S

from tai42_skeleton.conversations import caps as caps_module
from tai42_skeleton.conversations import ledger as ledger_module
from tai42_skeleton.conversations import mode_store as mode_store_module
from tai42_skeleton.conversations import pair_codes as pair_codes_module
from tai42_skeleton.conversations import persons as persons_module
from tai42_skeleton.conversations import redeem_throttle as throttle_module
from tai42_skeleton.conversations import target_config as target_config_module
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import overlap as overlap_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import route_identity as route_identity_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.conversations.turn import target as target_module
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.utils import redis_lease as redis_lease_module

from .._fakes.conversation_delivery import serve_delivery_app, serve_manager_to_turns_and_deliveries
from .._fakes.hooks_manager import RecordingHooksManager
from .._fakes.ownership_check import admit_every_use
from .conftest import (
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _api_route,
    _channel_route,
    _connected,
    _fake_bind,
    _FakeApp,
    _mode_store,
    _settle,
    _store,
    create_record,
    serve_record_store_client,
)
from .fake_record_redis import FakeRecordRedis


class _Tools(DeclaresNoRunKind):
    """A tool registry recording each dispatch; the tool echoes the turn's message."""

    def __init__(self) -> None:
        self.dispatched: list[tuple[str, dict]] = []

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, retry=None):
        self.dispatched.append((key, arguments))
        return f"echo: {arguments['message']}"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")
    monkeypatch.setenv("CONVERSATIONS_DELIVERY_GRACE_SECONDS", "1")
    caps_module._CAPS_CACHE.clear()
    fake = FakeRecordRedis()
    for module in (
        ledger_module,
        mode_store_module,
        persons_module,
        pair_codes_module,
        target_config_module,
        throttle_module,
        redis_lease_module,
    ):
        monkeypatch.setattr(module, "client_ctx", client_ctx_yielding(fake))
    serve_record_store_client(monkeypatch, client_ctx_yielding(fake))
    monkeypatch.setattr(route_identity_module, "bind_execution_identity", _fake_bind)
    monkeypatch.setattr(route_identity_module, "check_act", admit_every_use)
    hooks = RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    return fake


def _wire(monkeypatch, manager: FakeManager, channel: FakeChannel | None = None) -> _Tools:
    serve_manager_to_turns_and_deliveries(monkeypatch, manager)
    tools = _Tools()
    monkeypatch.setattr(accessors_module, "_tools", lambda: tools)
    if channel is not None:
        # The reply's send and the turn's reply-window read resolve the SAME registered channel.
        serve_delivery_app(monkeypatch, _FakeApp(channel))
        monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))
    return tools


async def _accept(text: str = "help") -> str:
    return await intake_module.accept(
        "twilio",
        "+15550001111",
        "+15550002222",
        "+15550002222",
        text,
        "PID1",
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


# -- channel door ------------------------------------------------------------


async def test_manual_channel_tool_dispatches_no_tool_and_records_silent(env, monkeypatch):
    channel = FakeChannel()
    tools = _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel)

    message_id = await _accept()
    await _settle()

    assert tools.dispatched == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.target_action == "none"
    assert record.answer_status is None
    assert record.error is None
    assert channel.sends == []


async def test_manual_channel_session_kind_route_delivers_no_input_and_records_silent(env, monkeypatch):
    async def _never_delivered(*args, **kwargs):
        raise AssertionError("a manual-mode turn delivers no input")

    monkeypatch.setattr(session_turn_module, "_run_session_turn", _never_delivered)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="agent")), channel)

    message_id = await _accept()
    await _settle()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []


async def test_person_thread_manual_fold_records_silent_not_error(env, monkeypatch):
    # A LINKED person's aggregated thread folds to manual when ANY spanned route defaults manual:
    # the turn runs no target and records silent, never an error.
    from datetime import UTC, datetime

    from tai42_contract.conversations import Person, PersonAddress

    person = Person(
        person_id="p9",
        target_kind="tool",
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
        target_kind="tool",
        target_name="echo",
        runs_as="svc",
        our_identity="+15550003333",
        initial_mode="manual",
        runs_as_fingerprint="fp-1",
    )
    route = _channel_route(initial_mode="agent", target_kind="tool")
    tools = _wire(monkeypatch, FakeManager(route, line_b))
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

    resolved, owed_greeting_thread_id = await target_module._resolve_turn_record(
        route=route, intake=intake, text="help", batch=overlap_module.Batch(lead=intake, members=[intake])
    )
    completed = await target_module._persist_completed(
        resolved, intake.message_id, route=route, owed_greeting_thread_id=owed_greeting_thread_id
    )

    assert completed.delivery_status is DeliveryStatus.SILENT
    assert tools.dispatched == []
    stored = await _store().get_record("pm1")
    assert stored is not None
    assert stored.delivery_status is DeliveryStatus.SILENT
    assert stored.error is None


async def test_manual_mode_via_a_thread_override_over_an_agent_mode_default_route(env, monkeypatch):
    channel = FakeChannel()
    tools = _wire(monkeypatch, FakeManager(_channel_route(initial_mode="agent", target_kind="tool")), channel)
    # The route defaults to agent mode, but a per-thread override flips this one thread to manual.
    await _mode_store().set_mode("bridge:line:+15550002222", "manual")

    await _accept()
    await _settle()

    assert tools.dispatched == []
    assert channel.sends == []


async def test_an_agent_mode_default_route_still_runs_the_turn(env, monkeypatch):
    channel = FakeChannel()
    tools = _wire(monkeypatch, FakeManager(_channel_route(initial_mode="agent", target_kind="tool")), channel)

    await _accept()
    await _settle()

    assert [key for key, _arguments in tools.dispatched] == ["echo"]
    assert channel.sends[0].message == "echo: help"


# -- api door ----------------------------------------------------------------


async def test_manual_api_delivers_the_silent_marker(env, monkeypatch):
    route = _api_route(initial_mode="manual").model_copy(update={"target_kind": "tool"})
    tools = _wire(monkeypatch, FakeManager(route))

    result = await api_door_module.submit_api_message(
        "chat", "u1", "help", "caller-1", wait_seconds=WAIT_TIMEOUT_S, client_connected=_connected
    )
    await _settle()

    # The sync-wait returns the silent marker (no answer text) and the turn never ran.
    assert result.answer is not None
    assert result.answer.status == "silent"
    assert result.answer.answer is None
    assert tools.dispatched == []


# -- pairing stays live ------------------------------------------------------


async def test_manual_mode_keeps_a_pairing_turn_live(env, monkeypatch):
    # A /link on a multichannel target still mints a code and replies, even in manual mode:
    # pairing is a platform control turn, dispatched on its own path, never the target turn.
    channel = FakeChannel()
    tools = _wire(monkeypatch, FakeManager(_channel_route(initial_mode="manual", target_kind="tool")), channel)
    # Seed the multichannel config row (the record fake carries no config put Lua).
    env.seed_target_config(TargetConversationConfig(target_kind="tool", target_name="echo", multichannel=True))

    await _accept("/link")
    await _settle()

    # The pairing reply went out (a code was minted and sent), and the target turn never ran.
    assert tools.dispatched == []
    assert len(channel.sends) == 1
    assert "pairing code" in channel.sends[0].message.lower()
