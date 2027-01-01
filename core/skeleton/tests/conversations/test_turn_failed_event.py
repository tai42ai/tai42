"""The ``conversations_turn_failed`` platform event: emitted once for every stored failed turn.

A failed turn emits the event once its record's write has landed, whoever sent the turn and whether
or not the participant is sent a line: a live message turn, a live event turn, a stranded turn the
re-drive fails and a parked turn's failed completion alike. A successful turn emits nothing, and a
re-drive that lost its guard (the outcome it built was never stored) emits nothing. A hooks-manager
fault never changes the stored outcome.
"""

from __future__ import annotations

from tai42_contract.interactions import PARK_COMPLETION_FAILED, RunTerminalFailed
from tests._fakes.reply_texts import reply_texts_in

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.drawn_replies import built_in_text
from tai42_skeleton.conversations.models import DeliveryStatus
from tai42_skeleton.conversations.turn import completion_delivery as completion_delivery_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn.failed_turn import TURN_FAILED_EVENT_TOPIC
from tai42_skeleton.hooks import manager_reach
from tai42_skeleton.interactions.terminal_failure import failed_outcome_detail

from .._fakes.hooks_manager import FailingHooksManager, RecordingHooksManager
from .conftest import (
    EchoTool,
    FakeChannel,
    FakeManager,
    _channel_route,
    _connected,
    _create_stranded_intake,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    serve_tool,
)
from .failing_turns import (
    OUTCOME,
    ROUTE_TEXT,
    accept_turn,
    event_submission,
    fire_in_delivery,
    open_channel_thread,
    raising,
)
from .stranded_event_records import accepted_event_record, strand_event_record


class _RecordingHooksManager(RecordingHooksManager):
    def turn_failed(self) -> list[dict]:
        return [event.payload for event in self.events if event.topic == TURN_FAILED_EVENT_TOPIC]


def _recording_hooks(monkeypatch) -> _RecordingHooksManager:
    hooks = _RecordingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)
    return hooks


def test_the_topic_name_is_the_documented_one():
    assert TURN_FAILED_EVENT_TOPIC == "conversations_turn_failed"


async def test_a_failed_message_turn_emits_the_event_once(conversations_env, monkeypatch):
    hooks = _recording_hooks(monkeypatch)
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer == ROUTE_TEXT
    assert hooks.turn_failed() == [
        {
            "message_id": message_id,
            "thread_id": "bridge:tool-line:+15550002222",
            "route_name": "tool-line",
            "door": "channel:twilio",
            "client_address": "+15550002222",
            "inbound_kind": "message",
            "error": failed_outcome_detail(OUTCOME),
            "failure_kind": "run_failed",
        }
    ]


async def test_a_failed_event_turn_is_logged_with_its_record_and_emits_the_event_once(
    conversations_env, monkeypatch, caplog
):
    hooks = _recording_hooks(monkeypatch)
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    await open_channel_thread(conversations_env, monkeypatch, channel)
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))

    result = await event_door_module.submit_event(
        "tool-line", event_submission(address="+15550002222"), "svc-int", client_connected=_connected
    )
    await _settle()

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert record.delivery_status is DeliveryStatus.SILENT
    assert channel.sends == []
    assert [
        logged.getMessage() for logged in caplog.records if "owes the participant no line" in logged.getMessage()
    ] == [
        f"conversations: the event turn {result.message_id} on route 'tool-line' failed and owes the participant no "
        f"line; nothing is sent to them and the record carries the error: {record.error}"
    ]
    assert hooks.turn_failed() == [
        {
            "message_id": result.message_id,
            "thread_id": "bridge:tool-line:+15550002222",
            "route_name": "tool-line",
            "door": "channel:twilio",
            "client_address": "+15550002222",
            "inbound_kind": "event",
            "error": failed_outcome_detail(OUTCOME),
            "failure_kind": "run_failed",
        }
    ]


async def test_a_successful_turn_emits_no_event(conversations_env, monkeypatch):
    hooks = _recording_hooks(monkeypatch)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    _wire_tool(monkeypatch, lambda _kw: "all good")

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "answered"
    assert hooks.turn_failed() == []


async def test_a_stranded_turn_the_redrive_fails_emits_the_event_once(conversations_env, monkeypatch):
    hooks = _recording_hooks(monkeypatch)
    agent = EchoTool()
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="tool")), channel)
    serve_tool(monkeypatch, agent)
    store = _store()
    await _create_stranded_intake(store, conversations_env, "stranded")
    assert await store.claim_inbound("twilio", "PID1", "stranded") == "stranded"

    await redrive_module.redrive_accepted()
    await _settle()

    assert [n.message for n in channel.sends] == [built_in_text("error")]
    assert hooks.turn_failed() == [
        {
            "message_id": "stranded",
            "thread_id": "bridge:line:+15550002222",
            "route_name": "line",
            "door": "channel:twilio",
            "client_address": "+15550002222",
            "inbound_kind": "message",
            "error": "turn was interrupted before it produced an answer",
            "failure_kind": "interrupted",
        }
    ]


async def test_a_redrive_that_loses_the_guard_emits_no_event(conversations_env, monkeypatch):
    hooks = _recording_hooks(monkeypatch)
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_tool_channel_route()), channel)
    store = _store()
    record = accepted_event_record("raced-event")
    await strand_event_record(store, conversations_env, record)
    assert await store.claim_event("tool-line", "evt-1", "raced-event") == "raced-event"

    async def _lost_the_guard(self, completed):
        return 0

    monkeypatch.setattr(records_module.ConversationRecordStore, "complete_record", _lost_the_guard)

    await redrive_module.redrive_accepted()
    await _settle()

    assert hooks.turn_failed() == []
    assert channel.sends == []


async def test_a_failed_completion_of_a_parked_turn_emits_the_event_once(conversations_env, monkeypatch):
    hooks = _recording_hooks(monkeypatch)
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )

    out = await fire_in_delivery(
        completion_delivery_module.deliver_tool_completion,
        thread_id="bridge:tool-line:+15550002222",
        route_name="tool-line",
        client_address="+15550002222",
        completion_id="c-1",
        result=OUTCOME,
        status=PARK_COMPLETION_FAILED,
        inbound_kind="event",
        target_name="echo-tool",
    )
    await _settle()

    assert out == {"message_id": "c-1"}
    assert channel.sends == []
    assert hooks.turn_failed() == [
        {
            "message_id": "c-1",
            "thread_id": "bridge:tool-line:+15550002222",
            "route_name": "tool-line",
            "door": "channel:twilio",
            "client_address": "+15550002222",
            "inbound_kind": "event",
            "error": failed_outcome_detail(OUTCOME),
            "failure_kind": "run_failed",
        }
    ]


async def test_a_hooks_manager_fault_leaves_the_failed_turn_stored_as_it_was(conversations_env, monkeypatch):
    channel = FakeChannel()
    _wire(
        monkeypatch,
        FakeManager(_tool_channel_route(reply_texts=reply_texts_in("es", error=ROUTE_TEXT), locale="es")),
        channel,
    )
    _wire_tool(monkeypatch, raising(RunTerminalFailed(OUTCOME)))
    hooks = FailingHooksManager()
    monkeypatch.setattr(manager_reach, "_hooks_manager_reader", lambda: hooks)

    message_id = await accept_turn()

    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.error == failed_outcome_detail(OUTCOME)
    assert [n.message for n in channel.sends] == [ROUTE_TEXT]
    assert hooks.topics.count(TURN_FAILED_EVENT_TOPIC) == 1
