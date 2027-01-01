"""The ``turn.reply_window`` block: read once per tool turn from the channel, fresh again on a late reply.

An agent or session target's turn reads none.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import pytest
from tai42_contract.channels import ReplyWindow
from tai42_contract.conversations import ConversationEvent, ConversationEventSubmission
from tai42_contract.interactions import PARK_COMPLETION_SUCCEEDED

from tai42_skeleton.conversations import delivery_api as delivery_api_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import api_door as api_door_module
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import intake as intake_module
from tai42_skeleton.conversations.turn import outcome as outcome_module
from tai42_skeleton.conversations.turn import record as record_module
from tai42_skeleton.conversations.turn import reply_window as reply_window_module
from tai42_skeleton.conversations.turn import session_turn as session_turn_module
from tai42_skeleton.conversations.turn.reply_window import read_turn_reply_window
from tai42_skeleton.runs.chokepoint import delivery_fire

from .conftest import (
    _TURN_LOGGER,
    FakeChannel,
    FakeManager,
    _accepting_callback,
    _channel_route,
    _connected,
    _FakeApp,
    _settle,
    _store,
    _tool_api_route,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
)

CLOSES_AT = datetime(2026, 10, 23, 9, 30, tzinfo=UTC)
OPEN = ReplyWindow(state="open", closes_at=CLOSES_AT)
OPEN_JSON = {"state": "open", "closes_at": "2026-10-23T09:30:00Z"}
CLOSED = ReplyWindow(state="closed", closes_at=None)
NONE_JSON = {"state": "none", "closes_at": None}
OUR_IDENTITY = "+15550001111"
CLIENT = "+15550002222"


class WindowChannel(FakeChannel):
    """A channel that reports a reply window: the value it holds, or the exception it holds raised."""

    def __init__(self, window: object) -> None:
        super().__init__()
        self.window = window
        self.reads: list[tuple[str, str | None]] = []

    async def reply_window(self, *, recipient: str, sender_identity: str | None = None) -> object:
        self.reads.append((recipient, sender_identity))
        if isinstance(self.window, Exception):
            raise self.window
        return self.window


class _NoChannels:
    def get(self, name: str) -> FakeChannel:
        raise KeyError(f"unknown channel {name!r}")


class _NoChannelsApp:
    channels = _NoChannels()


def _reply_window_errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _TURN_LOGGER and r.levelno == logging.ERROR and "reply window" in r.getMessage()
    ]


# --- The read helper ------------------------------------------------------------


async def test_no_channel_reads_none():
    assert await read_turn_reply_window(None, None, CLIENT) == ReplyWindow(state="none", closes_at=None)


async def test_no_client_address_reads_none(monkeypatch):
    channel = WindowChannel(OPEN)
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))

    assert await read_turn_reply_window("twilio", OUR_IDENTITY, None) == ReplyWindow(state="none", closes_at=None)
    assert channel.reads == []


async def test_a_channel_without_the_member_reads_none(monkeypatch):
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(FakeChannel()))

    assert await read_turn_reply_window("twilio", OUR_IDENTITY, CLIENT) == ReplyWindow(state="none", closes_at=None)


async def test_the_member_is_asked_for_the_pair(monkeypatch):
    channel = WindowChannel(OPEN)
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(channel))

    assert await read_turn_reply_window("twilio", OUR_IDENTITY, CLIENT) == OPEN
    assert channel.reads == [(CLIENT, OUR_IDENTITY)]


async def test_an_unregistered_channel_raises(monkeypatch):
    monkeypatch.setattr(reply_window_module, "tai42_app", _NoChannelsApp())

    with pytest.raises(KeyError, match="twilio"):
        await read_turn_reply_window("twilio", OUR_IDENTITY, CLIENT)


@pytest.mark.parametrize("returned", [None, {"state": "open"}, "open"])
async def test_a_member_returning_something_else_raises(monkeypatch, returned):
    monkeypatch.setattr(reply_window_module, "tai42_app", _FakeApp(WindowChannel(returned)))

    with pytest.raises(TypeError, match="ReplyWindow"):
        await read_turn_reply_window("twilio", OUR_IDENTITY, CLIENT)


# --- On the live turn -------------------------------------------------------------


async def test_a_tool_turn_carries_the_channel_window(conversations_env, monkeypatch):
    channel = WindowChannel(OPEN)
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio", OUR_IDENTITY, CLIENT, CLIENT, "hi", "PID1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert tools.calls[0]["arguments"]["turn"]["reply_window"] == OPEN_JSON
    assert channel.reads == [(CLIENT, OUR_IDENTITY)]


async def test_a_tool_turn_on_a_channel_without_the_member_carries_none(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")

    await intake_module.accept(
        "twilio", OUR_IDENTITY, CLIENT, CLIENT, "hi", "PID1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert tools.calls[0]["arguments"]["turn"]["reply_window"] == NONE_JSON


async def test_an_api_door_turn_carries_none(conversations_env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_api_route()))
    monkeypatch.setattr(reply_window_module, "tai42_app", _NoChannelsApp())
    tools = _wire_tool(monkeypatch, lambda kw: "ok")
    monkeypatch.setattr(delivery_api_module, "_post_callback", _accepting_callback())

    await api_door_module.submit_api_message(
        "tool-api", "user-7", "hi", "alice", wait_seconds=5, client_connected=_connected
    )
    await _settle()

    assert tools.calls[0]["arguments"]["turn"]["reply_window"] == NONE_JSON


async def test_an_event_door_turn_carries_the_channel_window(conversations_env, monkeypatch):
    channel = WindowChannel(CLOSED)
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    conversations_env.seed_route("tool-line")
    _wire_tool(monkeypatch, lambda kw: "seed")
    await intake_module.accept(
        "twilio", OUR_IDENTITY, CLIENT, CLIENT, "hello", "SEED", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()
    channel.window = OPEN
    tools = _wire_tool(monkeypatch, lambda kw: "handled")

    submission = ConversationEventSubmission(
        address=CLIENT, thread_id=None, event=ConversationEvent(event_id="evt-1", kind="provider.update", payload={})
    )
    await event_door_module.submit_event("tool-line", submission, "svc-int", client_connected=_connected)
    await _settle()

    assert tools.calls[-1]["arguments"]["turn"]["reply_window"] == OPEN_JSON
    assert channel.reads[-1] == (CLIENT, OUR_IDENTITY)


@pytest.mark.parametrize(
    ("window", "error_class"),
    [(ConnectionError("vendor store down"), "ConnectionError"), ({"state": "open"}, "TypeError")],
)
async def test_a_failed_read_is_a_recorded_error_outcome(conversations_env, monkeypatch, caplog, window, error_class):
    channel = WindowChannel(window)
    route = _tool_channel_route()
    _wire(monkeypatch, FakeManager(route), channel)
    tools = _wire_tool(monkeypatch, lambda kw: "never")

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER):
        message_id = await intake_module.accept(
            "twilio",
            OUR_IDENTITY,
            CLIENT,
            CLIENT,
            "hi",
            "PID1",
            medium_message_id=None,
            reply_to_medium_message_id=None,
        )
        await _settle()

    assert tools.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == f"reply window read failed ({error_class})"
    assert record.answer == built_in_text("error")
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    errors = _reply_window_errors(caplog)
    assert len(errors) == 1
    assert errors[0].exc_info is not None


@pytest.mark.parametrize("target_kind", ["agent", "session"])
async def test_an_agent_or_session_target_turn_reads_no_window(conversations_env, monkeypatch, target_kind):
    channel = WindowChannel(ConnectionError("vendor store down"))
    _wire(monkeypatch, FakeManager(_channel_route(target_kind=target_kind)), channel)
    delivered: list[str] = []

    async def _deliver(route, text, *, record, attachments):
        delivered.append(text)
        return outcome_module._SilentOutcome()

    monkeypatch.setattr(session_turn_module, "_run_session_turn", _deliver)

    message_id = await intake_module.accept(
        "twilio", OUR_IDENTITY, CLIENT, CLIENT, "hi", "PID1", medium_message_id=None, reply_to_medium_message_id=None
    )
    await _settle()

    assert delivered == ["hi"]
    assert channel.reads == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.error is None


# --- On the late reply --------------------------------------------------------------


async def _seed_intake(route) -> None:
    intake = record_module._new_record(
        route=route,
        message_id="intake-1",
        thread_id=f"bridge:{route.route_name}:{CLIENT}",
        client_address=CLIENT,
        caller_principal=None,
        provider_message_id="PID1",
        inbound_text="hi",
        delivery_status=DeliveryStatus.SILENT,
        # The parked turn ran against the route's target.
        target_action="started",
        target_kind=route.target_kind,
        target_name=route.target_name,
    )
    await create_record(_store(), intake, route=route)


async def test_a_late_tool_reply_reads_the_window_fresh(conversations_env, monkeypatch):
    channel = WindowChannel(CLOSED)
    route = _tool_channel_route(reply_expr="$turn.reply_window | tojson")
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_intake(route)
    channel.window = OPEN

    with delivery_fire("c-late"):
        out = await completion_delivery_module.deliver_tool_completion(
            thread_id=f"bridge:tool-line:{CLIENT}",
            route_name="tool-line",
            client_address=CLIENT,
            inbound_kind="message",
            target_name="echo-tool",
            completion_id="c-late",
            result={"x": 1},
            status=PARK_COMPLETION_SUCCEEDED,
            message_id="intake-1",
        )
    await _settle()

    assert out == {"message_id": "c-late"}
    delivered = await _store().get_record("c-late")
    assert delivered is not None
    assert json.loads(delivered.answer or "") == OPEN_JSON
    assert channel.reads == [(CLIENT, OUR_IDENTITY)]


async def test_a_late_read_fault_delivers_the_client_safe_notice(conversations_env, monkeypatch, caplog):
    channel = WindowChannel(ConnectionError("vendor store down"))
    route = _tool_channel_route(reply_expr="$turn.reply_window | tojson")
    deliver = completion_delivery_module.deliver_tool_completion
    _wire(monkeypatch, FakeManager(route), channel)
    await _seed_intake(route)

    with caplog.at_level(logging.ERROR, logger=_TURN_LOGGER), delivery_fire("c-fault"):
        out = await deliver(
            thread_id=f"bridge:{route.route_name}:{CLIENT}",
            route_name=route.route_name,
            client_address=CLIENT,
            inbound_kind="message",
            target_name=route.target_name,
            completion_id="c-fault",
            result={"x": 1},
            status=PARK_COMPLETION_SUCCEEDED,
            message_id="intake-1",
        )
    await _settle()

    assert out == {"message_id": "c-fault"}
    delivered = await _store().get_record("c-fault")
    assert delivered is not None
    assert delivered.answer == built_in_text("error")
    assert [n.message for n in channel.sends] == [built_in_text("error")]
    failures = [r for r in caplog.records if r.name == _TURN_LOGGER and r.levelno == logging.ERROR]
    assert len(failures) == 1
    assert failures[0].exc_info is not None
