"""A structured event on an agent- or a session-targeted route: an input of the thread's session, as a message is.

The event goes to the session of the thread it names, its text what the route's start program built from the payload's
``event`` key, else the event as JSON text, its ``reply_to`` the thread's address. It opens no thread and starts no turn
in a manual period. No participant sent it, so no catalogue line answers it: its refusal, its drop and its turn that
ends with no reply send nothing, and a reply to it carries its kind, so a part the channel refuses earns no notice. An
event the session's kind was never handed reaches the session's next turn as a line of its JSON, and a tool target's
turn in ``turn.lines``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from tai42_contract.conversations import (
    ConversationEvent,
    ConversationEventSubmission,
    ConversationRoute,
    ConversationTargetKind,
)
from tai42_contract.sessions import SessionInput
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.turn import errors as errors_module
from tai42_skeleton.conversations.turn import event_door as event_door_module
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.conversations.turn.api_wait import ApiSubmitResult
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.sessions.session_map import RecordKeyClaim
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.input_shaping import ShapedInput

from .conftest import FakeChannel, FakeManager, _channel_route, _connected, _settle, _store, _wire, opened_route_turn
from .session_delivery import SENDER, FakeSessions, accept_message, serve_sessions
from .session_route_wiring import (
    SESSION,
    client_message,
    delivered_message,
    said,
    session_route,
    started_message,
    stored_record,
    turn_opening,
    wire_session_route,
)
from .thread_records import ADDRESS, THREAD, THREAD_BASE_EPOCH, seed

_EVENT = ConversationEvent(event_id="evt-1", kind="provider.update", payload={"n": 1})
#: The event as JSON text: its id, kind and payload, as a tool target's payload carries them.
_EVENT_TEXT = json.dumps({"id": "evt-1", "kind": "provider.update", "payload": {"n": 1}})


@pytest.fixture(autouse=True)
def _routing(conversations_env) -> None:
    """The ``line`` route's routing row, which a record's create indexes its thread under."""
    conversations_env.seed_route("line")


@pytest.fixture(params=["agent", "session"])
def target_kind(request) -> ConversationTargetKind:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return request.param


def _route(target_kind: ConversationTargetKind, **fields: Any) -> ConversationRoute:
    """The ``line`` route: an ``agent`` target, or a ``session`` target naming ``s-9``."""
    route = _channel_route(target_kind=target_kind, **fields)
    return route.model_copy(update={"target_name": "s-9"}) if target_kind == "session" else route


def _session_of(target_kind: str) -> str:
    """The session the address's thread reaches: the one the session map opens, or the one the target names."""
    return "s-9" if target_kind == "session" else "s-1"


async def _submitted(**named: str) -> ApiSubmitResult:
    """Submit :data:`_EVENT` to the thread ``named`` names on the ``line`` route, its turn run to its end."""
    result = await event_door_module.submit_event(
        "line",
        ConversationEventSubmission(event=_EVENT, wait_seconds=0, **named),
        "svc-int",
        client_connected=_connected,
    )
    await _settle()
    return result


def _event_record(message_id: str, at: float, *, delivered: bool, **over: Any) -> ConversationRecord:
    """An event on the thread: one delivered as the session's input, or one whose turn reached no session."""
    fields: dict[str, Any] = {
        "inbound_kind": "event",
        "inbound_event": _EVENT.model_dump(mode="json"),
        "inbound_text": "",
        **over,
    }
    if delivered:
        return delivered_message(message_id, at, **fields)
    return client_message(message_id, at, **fields)


# -- the event door ---------------------------------------------------------------------------------


@pytest.mark.parametrize("named", [{"address": SENDER}, {"thread_id": f"bridge:line:{SENDER}"}], ids=["address", "id"])
async def test_an_event_goes_to_the_session_of_the_thread_it_names_as_its_json_text(monkeypatch, target_kind, named):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_route(target_kind)), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions())
    await accept_message()

    result = await _submitted(**named)

    session = _session_of(target_kind)
    assert sessions.inputs[1] == (
        session,
        SessionInput(text=_EVENT_TEXT),
        {"route": "line", "address": SENDER, "message_id": result.message_id, "inbound_kind": "event"},
        "channel:twilio",
    )
    if target_kind == "agent":
        assert sessions.claims[1] == ("echo", RecordKeyClaim(kind="route", name="line", key=SENDER))
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert (record.delivery_status, record.target_kind, record.target_name) == (
        DeliveryStatus.SILENT,
        "session",
        session,
    )
    assert (record.inbound_kind, record.reply_pending, record.target_action) == ("event", True, "none")
    assert channel.sends == []


async def test_an_event_for_a_thread_the_route_does_not_hold_is_not_found(monkeypatch, target_kind):
    _wire(monkeypatch, FakeManager(_route(target_kind)), FakeChannel())
    sessions = serve_sessions(monkeypatch, FakeSessions())

    with pytest.raises(errors_module.ThreadNotFoundError):
        await _submitted(address=SENDER)

    assert (sessions.claims, sessions.inputs) == ([], [])


async def test_an_event_in_a_manual_period_starts_no_turn(monkeypatch, target_kind):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_route(target_kind, initial_mode="manual")), channel)
    sessions = serve_sessions(monkeypatch, FakeSessions())
    await accept_message()

    result = await _submitted(address=SENDER)

    assert (sessions.claims, sessions.inputs) == ([], [])
    record = await _store().get_record(result.message_id)
    assert record is not None
    assert (record.delivery_status, record.target_action, record.reply_pending) == (
        DeliveryStatus.SILENT,
        "none",
        False,
    )
    assert channel.sends == []


async def test_an_event_the_session_refuses_is_the_route_s_failed_turn_and_sends_nothing(monkeypatch, target_kind):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_route(target_kind)), channel)
    refusal = NotFoundError("session s-1 is not yours or does not exist")
    serve_sessions(monkeypatch, FakeSessions(delivered=[{"input_id": "in-1", "turn": None}, refusal]))
    await accept_message()

    result = await _submitted(address=SENDER)

    record = await _store().get_record(result.message_id)
    assert record is not None
    assert (record.answer_status, record.error, record.answer) == ("error", f"input refused: {refusal}", None)
    assert channel.sends == []


# -- the start program --------------------------------------------------------------------------------


async def test_the_start_program_builds_an_event_s_input_from_the_payload_s_event_key(monkeypatch, target_kind):
    start = TemplatedText(content='{text: "\\(.event.kind) \\(.event.payload.n) \\(.message)"}')
    wire_session_route(monkeypatch, session_route(target_kind).model_copy(update={"start_expr": start}))
    await seed(_event_record("e1", THREAD_BASE_EPOCH, delivered=True))

    opened = await opened_route_turn(turn_opening("e1", _EVENT_TEXT))

    assert opened.input == ShapedInput(text="provider.update 1 null")


# -- the lines: an event the session's kind was never handed ------------------------------------------


async def test_an_event_in_a_manual_period_and_one_whose_input_was_dropped_reach_the_next_turn_as_its_json(
    monkeypatch, target_kind
):
    wire_session_route(monkeypatch, session_route(target_kind))
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        _event_record("e1", THREAD_BASE_EPOCH + 1, delivered=False, target=None),
        _event_record("e2", THREAD_BASE_EPOCH + 2, delivered=True),
        delivered_message("m3", THREAD_BASE_EPOCH + 3),
    )

    opened = await opened_route_turn(turn_opening("m3"))
    await opened.hand()

    assert said(opened.input.unseen) == [("user", _EVENT_TEXT), ("user", _EVENT_TEXT)]
    handed = await stored_record("m3")
    assert handed.memory_appended is not None
    assert handed.memory_appended.lines == {"e1": ["user"], "e2": ["user"]}


async def test_a_tool_target_s_turn_lines_carry_an_event_it_did_not_run_as_its_json():
    record = _event_record("e1", THREAD_BASE_EPOCH, delivered=False, target=("session", SESSION))

    unseen = await unseen_module.thread_unseen([record], truncated=False, target=("tool", "echo"))

    assert unseen.lines_block() == [{"role": "user", "content": _EVENT_TEXT, "attachments": []}]


# -- the replies: no catalogue line answers an event ----------------------------------------------------


@pytest.mark.parametrize("line", ["unavailable", "error"])
async def test_no_catalogue_line_is_sent_for_an_event_s_input_and_one_is_for_a_message_s(monkeypatch, line):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="session")), channel)
    await seed(
        _event_record("e1", THREAD_BASE_EPOCH, delivered=True),
        delivered_message("m2", THREAD_BASE_EPOCH + 1),
    )

    for answered in ("e1", "m2"):
        await send_session_reply(
            SessionReply(
                reply_id=f"session-s-1-input-{answered}",
                route_name="line",
                address=ADDRESS,
                text=None,
                inbound_kind="event" if answered == "e1" else "message",
                line=line,
                turn_message_id=answered,
            )
        )
    await _settle()

    assert await _store().get_record("session-s-1-input-e1") is None
    sent = await _store().get_record("session-s-1-input-m2")
    assert sent is not None
    assert (sent.inbound_kind, sent.turn_message_id, sent.thread_id) == ("message", None, THREAD)
    assert len(channel.sends) == 1


async def test_a_reply_to_an_event_carries_its_kind_so_its_refused_part_earns_no_notice(monkeypatch):
    channel = FakeChannel()
    _wire(monkeypatch, FakeManager(_channel_route(target_kind="session")), channel)
    await seed(_event_record("e1", THREAD_BASE_EPOCH, delivered=True))

    await send_session_reply(
        SessionReply(
            reply_id="session-s-1-7",
            route_name="line",
            address=ADDRESS,
            text="the answer",
            inbound_kind="event",
            session_id="s-1",
            turn_message_id="e1",
        )
    )

    record = await _store().get_record("session-s-1-7")
    assert record is not None
    assert (record.inbound_kind, record.turn_message_id, record.answer) == ("event", "e1", "the answer")
    assert [sent.message for sent in channel.sends] == ["the answer"]
