"""The route's turn around a session's turn on a route's message: the thread's unseen lines and its state binding.

Driven through :class:`RouteTurns` as the session's holder drives it — open before the turn starts, hand as the turn's
last step before its kind runs, the binding's updates applied at its end — over the real record store on the faked
Redis and a neutral states facet, on an agent- and on a session-targeted route alike. A session is handed, once, every
line of its address's thread it neither wrote nor was handed, less what still waits: a message with no outcome yet, or
one whose input waits untaken on the session's queue, which is handed whole to a later turn where its own turn never
reached the kind. The lines are read first; the route's binding then injects into the whole input, which must stay
one, and its updates apply over the turn's value under the route's conversation context stored with the input.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.conversations import ConversationRoute, TargetConversationConfig, channel_door
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.models import AskSend, ConversationRecord, DeliveryStatus, MemoryAppended
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, InputBindingError
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.route_turn import RouteTurnOpening
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools.door_run import outermost_run

from ..tools._fake_states_facet import FakeStates, fake_app
from .conftest import (
    FakeChannel,
    FakeManager,
    _channel_route,
    _store,
    _wire,
    admits_no_media,
    create_record,
    opened_route_turn,
    serve_stores,
)

THREAD = "bridge:line:+15550002222"
OTHER_THREAD = "bridge:line:+15550003333"
T = 1_700_000_000.0
SESSION = "s-1"


class _TurnStates(FakeStates):
    """The neutral states facet, its ambient context the one the route's turn deposits."""

    def context(self):
        return current_state_context()


class _Configs:
    def __init__(self, binding: StateBinding | None) -> None:
        self._binding = binding

    async def get(self, target_kind, target_name):
        return TargetConversationConfig(target_kind=target_kind, target_name=target_name, state_binding=self._binding)


def _session_route(target_kind: str = "session") -> ConversationRoute:
    """The ``line`` route: a ``session`` target naming :data:`SESSION`, or an ``agent`` target naming a template."""
    target_name = SESSION if target_kind == "session" else "helper"
    return _channel_route(target_kind=target_kind).model_copy(update={"target_name": target_name})  # type: ignore[arg-type]


@pytest.fixture(params=["agent", "session"])
def target_kind(request) -> str:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return request.param


@pytest.fixture
def route(conversations_env, monkeypatch, target_kind):
    """The route over the real record store on the faked Redis, its target config serving no binding."""
    conversations_env.seed_route("line")
    return _wired(monkeypatch, None, target_kind=target_kind)


def _wired(
    monkeypatch,
    binding: StateBinding | None,
    states: FakeStates | None = None,
    *,
    target_kind: str = "session",
    channel: FakeChannel | None = None,
) -> FakeStates:
    states = states if states is not None else _TurnStates(record={"note": "n1"})
    _wire(
        monkeypatch, serve_stores(FakeManager(_session_route(target_kind)), target_configs=_Configs(binding)), channel
    )
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    return states


def _client(
    message_id: str,
    at: float,
    *,
    status: str = "silent",
    target: tuple[str, str] | None = ("session", SESSION),
    target_action: str | None = "none",
    thread: str = THREAD,
    **over: Any,
) -> ConversationRecord:
    outcome: dict[str, Any] = {
        "silent": {"delivery_status": DeliveryStatus.SILENT},
        "pending": {"delivery_status": DeliveryStatus.ACCEPTED},
        "error": {
            "delivery_status": DeliveryStatus.PENDING_DELIVERY,
            "answer_status": "error",
            "answer": f"line {message_id}",
            "error": "internal detail",
        },
    }[status]
    target_fields = {} if target is None else {"target_kind": target[0], "target_name": target[1]}
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=thread,
        client_address=thread.rsplit(":", 1)[1],
        our_identity="+15550001111",
        provider_message_id=f"P-{message_id}",
        origin="client",
        inbound_text=f"text {message_id}",
        target_action=target_action if target is not None else None,  # type: ignore[arg-type]
        created_at=at,
        updated_at=at,
        **outcome,
        **target_fields,
        **over,
    )


def _delivered(message_id: str, at: float, **over: Any) -> ConversationRecord:
    """A message delivered as the session's input: ``silent``, its reply the session's, ``target_action`` ``none``."""
    return _client(message_id, at, reply_pending=True, **over)


def _started(message_id: str, at: float, *, session: str = SESSION, **over: Any) -> ConversationRecord:
    """A message whose turn handed the session's kind its input."""
    return _client(message_id, at, target=("session", session), target_action="started", reply_pending=True, **over)


def _operator(
    message_id: str,
    at: float,
    *,
    session: str | None = None,
    turn: str | None = None,
    thread: str = THREAD,
    **over: Any,
) -> ConversationRecord:
    """An ``operator`` record: a session's reply naming it (and the turn it answers), else a catalogue line."""
    target = {} if session is None else {"target_kind": "session", "target_name": session}
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=thread,
        client_address=thread.rsplit(":", 1)[1],
        our_identity="+15550001111",
        origin="operator",
        caller_principal="platform:session-reply",
        turn_message_id=turn,
        inbound_text="",
        answer_status="answered",
        answer=f"reply {message_id}" if session is not None else f"line {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
        **target,
        **over,
    )


def _reply(message_id: str, at: float, *, turn: str, session: str = SESSION) -> ConversationRecord:
    """A session's reply in its turn on ``turn``'s message."""
    return _operator(message_id, at, session=session, turn=turn)


def _operator_send(message_id: str, at: float, *, thread: str = THREAD) -> ConversationRecord:
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=thread,
        client_address=thread.rsplit(":", 1)[1],
        our_identity="+15550001111",
        origin="operator",
        operator_send=True,
        caller_principal="operator-1",
        inbound_text="",
        answer_status="answered",
        answer=f"sent {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
    )


def _send(message_id: str, at: float, *, session: str | None = None) -> ConversationRecord:
    """A send record made outside any turn: an ask naming the session that asks, else a send of no one's turn."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="send",
        sent_by="ask" if session is not None else "notify",
        ask=AskSend(interaction_id=f"i-{message_id}", answer_format="text", sensitive=False) if session else None,
        inbound_text="",
        answer_status="answered",
        answer=f"sent {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
        target_kind=None if session is None else "session",
        target_name=session,
    )


async def _seed(*records: ConversationRecord) -> None:
    for record in records:
        lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(_store(), record, intake_token=lease)


def _opening(
    message_id: str, text: str = "now", *, session: str = SESSION, queued: Iterable[str] = ()
) -> RouteTurnOpening:
    """The opening of ``session``'s turn on ``message_id``'s message, the ``queued`` messages' inputs waiting."""
    waiting = frozenset(queued)

    async def read_queued() -> frozenset[str]:
        return waiting

    return RouteTurnOpening(
        session_id=session,
        route_name="line",
        message_id=message_id,
        body=SessionInput(text=text),
        read_queued=read_queued,
        admit_media=admits_no_media,
    )


async def _handed(message_id: str, *, session: str = SESSION, queued: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Open the session's turn on ``message_id``'s message and hand it: the lines it was handed."""
    opened = await opened_route_turn(_opening(message_id, session=session, queued=queued))
    await opened.hand()
    return _said(opened.input.unseen)


def _said(lines: list[ShapedLine]) -> list[tuple[str, str]]:
    return [(line.role, line.content) for line in lines]


async def _record(message_id: str) -> ConversationRecord:
    record = await _store().get_record(message_id)
    assert record is not None
    return record


async def _dropped(message_id: str, at: float) -> None:
    """``message_id``'s input dropped with the ``unavailable`` line its sender reads; its record written no further."""
    await _seed(_operator(f"u-{message_id}", at))


# -- the thread's unseen, handed once --------------------------------------------------------------


async def test_a_session_is_handed_what_it_neither_wrote_nor_was_handed_since_its_last_turn(route):
    await _seed(
        _started("m1", T),
        _reply("r1", T + 1, turn="m1"),
        _operator_send("o1", T + 2),
        _delivered("m2", T + 3),
        _operator("e2", T + 4),
        _client("m3", T + 5, status="error", target=None),
        _send("n1", T + 6),
        _delivered("m4", T + 7),
    )

    lines = await _handed("m4")

    assert lines == [
        ("assistant", "sent o1"),
        ("user", "text m2"),
        ("assistant", "line e2"),
        ("user", "text m3"),
        ("assistant", "line m3"),
        ("assistant", "sent n1"),
    ]
    handed = await _record("m4")
    assert (handed.target_action, handed.unseen_pending) == ("started", [])
    assert handed.memory_appended == MemoryAppended(
        target_kind="session",
        target_name=SESSION,
        lines={
            "o1": ["assistant"],
            "m2": ["user"],
            "e2": ["assistant"],
            "m3": ["user", "assistant"],
            "n1": ["assistant"],
        },
    )


async def test_the_session_s_own_words_are_never_handed_to_it_and_never_stop_its_read(route):
    await _seed(
        _started("m1", T),
        _reply("r1", T + 1, turn="m1"),
        _operator_send("o1", T + 2),
        _operator("re", T + 3, session=SESSION),
        _send("a1", T + 4, session=SESSION),
        _reply("r2", T + 5, turn="m1"),
        _delivered("m2", T + 6),
    )

    assert await _handed("m2") == [("assistant", "sent o1")]


async def test_a_turn_that_failed_after_its_kind_ran_hands_its_error_line_and_not_its_message(route):
    await _seed(_started("m1", T), _operator("e1", T + 1), _delivered("m2", T + 2))

    assert await _handed("m2") == [("assistant", "line e1")]


async def test_a_message_waiting_on_the_queue_is_never_handed_and_runs_as_its_own_input(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))

    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert (await _record("m2")).unseen_pending == ["m1"]
    assert await _handed("m1") == []


async def test_a_newer_message_waiting_on_the_queue_is_neither_handed_nor_left_pending(route):
    await _seed(_started("m1", T), _delivered("m2", T + 1), _delivered("m3", T + 2))

    assert await _handed("m2", queued=["m3"]) == []
    assert (await _record("m2")).unseen_pending == []


async def test_a_message_at_intake_is_not_handed_and_refused_it_is_handed_with_its_refusal_line(route):
    await _seed(_started("m0", T), _client("m1", T + 1, status="pending", target=None), _delivered("m2", T + 2))
    assert await _handed("m2") == []
    assert (await _record("m2")).unseen_pending == ["m1"]

    assert await _store().complete_record(_client("m1", T + 1, status="error", target=None)) == 1
    await _seed(_delivered("m3", T + 3))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line m1")]


async def test_a_line_written_while_two_inputs_wait_is_handed_once_over_three_turns_in_record_order(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))

    assert await _handed("m1", queued=["m2"]) == [("assistant", "sent o1")]
    assert await _handed("m2") == []
    await _seed(_delivered("m3", T + 4))
    assert await _handed("m3") == []


async def test_an_engine_originated_turn_s_reply_is_never_handed_to_its_session(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    _wired(monkeypatch, None, target_kind=target_kind, channel=FakeChannel())
    await _seed(_started("m1", T), _reply("r1", T + 1, turn="m1"))
    await send_session_reply(
        SessionReply(
            reply_id=f"session-{SESSION}-9",
            route_name="line",
            address="+15550002222",
            text="woke up",
            engine_originated=True,
            session_id=SESSION,
        )
    )
    await _seed(_delivered("m2", time.time() + 1))

    assert await _handed("m2") == []


async def test_a_session_s_own_ask_is_never_handed_to_it_and_another_session_s_is(route):
    await _seed(
        _started("m1", T),
        _send("a1", T + 1, session=SESSION),
        _send("a2", T + 2, session="s-2"),
        _delivered("m2", T + 3),
    )

    assert await _handed("m2") == [("assistant", "sent a2")]


async def test_a_line_written_while_two_inputs_wait_is_handed_once_over_three_turns_in_the_opposite_order(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))

    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert await _handed("m1") == []
    await _seed(_delivered("m3", T + 4))
    assert await _handed("m3") == []


async def test_in_the_opposite_order_the_older_input_dropped_is_handed_once_with_its_line(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    await _dropped("m1", T + 4)
    await _seed(_delivered("m3", T + 5))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line u-m1")]
    await _seed(_delivered("m4", T + 6))
    assert await _handed("m4") == []


async def test_in_the_opposite_order_the_older_input_s_turn_taken_back_hands_its_message_once(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert await _handed("m1") == []
    await RouteTurns().take_back("m1")
    await _seed(_operator("e1", T + 4), _delivered("m3", T + 5))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line e1")]
    await _seed(_delivered("m4", T + 6))
    assert await _handed("m4") == []


async def test_a_message_another_target_still_runs_waits_and_is_read_again_once_it_ends(route):
    await _seed(
        _started("m0", T), _client("m1", T + 1, status="pending", target=("tool", "echo")), _delivered("m2", T + 2)
    )
    assert await _handed("m2") == []
    assert (await _record("m2")).unseen_pending == ["m1"]

    await _store().complete_record(
        _client("m1", T + 1, status="error", target=("tool", "echo"), target_action="started")
    )
    await _seed(_delivered("m3", T + 3))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line m1")]


async def test_a_new_session_of_the_address_is_handed_the_thread_back(route):
    await _seed(
        _started("m1", T, session="s-0"), _reply("r1", T + 1, turn="m1", session="s-0"), _delivered("m2", T + 2)
    )

    assert await _handed("m2") == [("user", "text m1"), ("assistant", "reply r1")]


async def test_a_session_that_started_no_turn_of_the_thread_reads_it_back_within_the_budget(route, monkeypatch, caplog):
    await _seed(
        _client("m1", T, status="error", target=("tool", "echo"), target_action="started"),
        _operator_send("o1", T + 1),
        _operator_send("o2", T + 2),
        _delivered("m2", T + 3),
    )
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)

    with caplog.at_level(logging.WARNING):
        lines = await _handed("m2")

    assert lines == [("assistant", "sent o1"), ("assistant", "sent o2")]
    assert "reached its budget" in caplog.text


async def test_each_address_of_one_session_is_handed_its_own_thread_and_its_turn_ends_no_other_s_read(route):
    await _seed(
        _started("a0", T),
        _operator_send("oa", T + 1),
        _started("b0", T + 2, thread=OTHER_THREAD),
        _operator_send("ob", T + 3, thread=OTHER_THREAD),
        _client("mb", T + 4, target=None, thread=OTHER_THREAD),
        _delivered("a1", T + 5),
        _delivered("b1", T + 6, thread=OTHER_THREAD),
    )

    assert await _handed("a1") == [("assistant", "sent oa")]
    assert await _handed("b1") == [("assistant", "sent ob"), ("user", "text mb")]


async def test_a_manual_period_s_message_and_the_operator_s_send_reach_that_address_s_next_turn(route):
    await _seed(
        _started("m0", T),
        _client("mm", T + 1, target=None),
        _operator_send("om", T + 2),
        _started("b0", T + 3, thread=OTHER_THREAD),
        _delivered("m1", T + 4),
        _delivered("b1", T + 5, thread=OTHER_THREAD),
    )

    assert await _handed("m1") == [("user", "text mm"), ("assistant", "sent om")]
    assert await _handed("b1") == []


async def test_a_handing_taken_back_leaves_the_message_and_the_lines_owed(route):
    await _seed(_started("m1", T), _operator_send("o1", T + 1), _delivered("m2", T + 2))
    await _handed("m2")

    await RouteTurns().take_back("m2")

    taken_back = await _record("m2")
    assert (taken_back.target_action, taken_back.unseen_pending, taken_back.memory_appended) == ("none", None, None)
    await _seed(_delivered("m3", T + 3))
    assert await _handed("m3") == [("assistant", "sent o1"), ("user", "text m2")]


async def test_a_take_back_made_again_by_the_next_holder_leaves_the_message_and_the_lines_owed_once(route):
    await _seed(_started("m1", T), _operator_send("o1", T + 1), _delivered("m2", T + 2))
    await _handed("m2")

    await RouteTurns().take_back("m2")
    await RouteTurns().take_back("m2")

    await _seed(_delivered("m3", T + 3))
    assert await _handed("m3") == [("assistant", "sent o1"), ("user", "text m2")]
    await _seed(_delivered("m4", T + 4))
    assert await _handed("m4") == []


async def test_the_last_turn_s_take_back_leaves_the_turn_before_it_in_force(route):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _operator_send("o1", T + 2), _delivered("m2", T + 3))
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    await _seed(_operator_send("o2", T + 4), _delivered("m3", T + 5))
    assert await _handed("m3", queued=["m1"]) == [("assistant", "sent o2")]

    await RouteTurns().take_back("m3")
    await _seed(_delivered("m4", T + 6))

    assert await _handed("m4", queued=["m1"]) == [("assistant", "sent o2"), ("user", "text m3")]
    assert (await _record("m4")).unseen_pending == ["m1"]


async def test_a_handing_outlives_the_route_turn_s_completion(route):
    await _seed(_client("m1", T, status="pending", target=None))
    await _handed("m1")

    assert await _store().complete_record(_delivered("m1", T)) == 1

    completed = await _record("m1")
    assert (completed.target_action, completed.target_kind, completed.target_name) == ("started", "session", SESSION)
    assert completed.unseen_pending == []
    assert "memory_appended" not in completed.caller_view()


async def test_taking_back_a_gone_record_is_logged(route, caplog):
    with caplog.at_level(logging.WARNING):
        await RouteTurns().take_back("gone")

    assert "record gone is gone" in caplog.text


async def test_handing_a_gone_record_raises(route):
    await _seed(_delivered("m1", T))
    opened = await opened_route_turn(_opening("m1"))
    await _store().delete_record(await _record("m1"))

    with pytest.raises(RuntimeError, match="is gone"):
        await opened.hand()


@pytest.mark.parametrize("failing", ["read_session_unseen", "read_queued"])
async def test_an_unseen_read_that_fails_fails_the_opening_and_leaves_no_scope(route, monkeypatch, failing):
    await _seed(_delivered("m1", T))

    async def fails(*args: Any, **kwargs: Any) -> frozenset[str]:
        raise ConnectionError("the store went away")

    opening = _opening("m1")
    if failing == "read_queued":
        opening = RouteTurnOpening(
            session_id=SESSION,
            route_name="line",
            message_id="m1",
            body=opening.body,
            read_queued=fails,
            admit_media=admits_no_media,
        )
    else:
        monkeypatch.setattr(route_turn_module, failing, fails)

    with pytest.raises(ConnectionError, match="went away"):
        await opened_route_turn(opening)
    assert outermost_run() is True
    assert current_state_context() is None


@pytest.mark.parametrize("gone", ["route", "record"])
async def test_an_opening_on_a_gone_route_or_record_raises(route, conversations_env, gone):
    await _seed(_delivered("m1", T))
    opening = replace(_opening("m1"), route_name="gone") if gone == "route" else _opening("missing")

    with pytest.raises(LookupError, match="no longer exists"):
        await opened_route_turn(opening)


# -- the route's state binding ----------------------------------------------------------------------

_LAST = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: {out: ., said: $input.text}}]'))
_HELD = StateUpdate(template_jq="mark", on="outcome")


def _binding(**attach: Any) -> StateBinding:
    attach.setdefault("state", "status")
    return StateBinding(states=[StateAttach(**attach)])


async def test_an_injection_writes_the_session_s_input(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    binding = _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")])
    states = _wired(monkeypatch, binding, target_kind=target_kind)
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await opened_route_turn(_opening("m1", "hi"))

    assert opened.input == ShapedInput(text="n1")
    assert opened.shaped == opened.input
    assert opened.binding is not None
    assert opened.binding.state_binding == binding
    ((_, subject),) = states.read_calls
    assert (subject.kind, subject.key) == ("thread", THREAD)


async def test_the_lines_are_read_before_the_binding_whose_injections_read_and_write_the_whole_input(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    injection = '"\\(.note): \\($input.text) after \\($input.unseen | map(.content) | join(", "))"'
    _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=injection), into="text")]),
        target_kind=target_kind,
    )
    await _seed(_started("m0", T), _operator_send("o1", T + 1), _delivered("m1", T + 2))

    opened = await opened_route_turn(_opening("m1", "hi"))

    assert opened.input == ShapedInput(
        text="n1: hi after sent o1", unseen=[ShapedLine(role="assistant", content="sent o1")]
    )


async def test_a_route_with_no_binding_shapes_nothing_the_record_stores(route):
    await _seed(_delivered("m1", T))

    opened = await opened_route_turn(_opening("m1", "hi"))

    assert (opened.input, opened.shaped, opened.binding) == (ShapedInput(text="hi"), None, None)


async def test_a_binding_naming_no_subject_keeps_one_record_per_address_s_thread_whatever_its_session(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    states = _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")]),
        target_kind=target_kind,
    )
    await _seed(_delivered("a1", T), _delivered("a2", T + 1), _delivered("b1", T + 2, thread=OTHER_THREAD))

    for message_id, session in (("a1", SESSION), ("a2", "s-2"), ("b1", SESSION)):
        await opened_route_turn(_opening(message_id, "hi", session=session))

    assert [(subject.kind, subject.key) for _, subject in states.read_calls] == [
        ("thread", THREAD),
        ("thread", THREAD),
        ("thread", OTHER_THREAD),
    ]


@pytest.mark.parametrize(
    ("into", "record"),
    [
        pytest.param("context", {"note": "n1"}, id="another field"),
        pytest.param("text", {"note": 7}, id="text not a string"),
        pytest.param("unseen", {"note": [{"role": "user"}]}, id="a line of another shape"),
    ],
)
async def test_an_injection_that_leaves_an_input_of_another_shape_fails_the_opening(
    conversations_env, monkeypatch, target_kind, into, record
):
    conversations_env.seed_route("line")
    _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into=into)]),
        _TurnStates(record=record),
        target_kind=target_kind,
    )
    await _seed(_client("m1", T, status="pending", target=None))

    with pytest.raises(InputBindingError, match="left an input of another shape"):
        await opened_route_turn(_opening("m1", "hi"))
    assert (outermost_run(), current_state_context()) == (True, None)
    assert (await _record("m1")).target_action is None


async def test_a_failed_injection_fails_the_opening(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note | error"), into="text")]),
        target_kind=target_kind,
    )
    await _seed(_client("m1", T, status="pending", target=None))

    with pytest.raises(InputBindingError, match="injection failed"):
        await opened_route_turn(_opening("m1", "hi"))
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_the_binding_runs_under_the_route_s_conversation_context_stored_with_it(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=[_LAST]), target_kind=target_kind)
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await opened_route_turn(_opening("m1", "hi"))

    assert opened.binding is not None
    context = opened.binding.state_context
    assert (context.door, context.thread, context.turn_id) == ("channel:twilio", THREAD, "m1")
    assert context.candidates is not None
    assert (context.candidates.target_kind, context.candidates.target_name) == (
        target_kind,
        _session_route(target_kind).target_name,
    )
    assert (outermost_run(), current_state_context()) == (True, None)


class _ContextStates(_TurnStates):
    """The neutral states facet, recording the ambient context each apply runs under."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.applied_under: list[Any] = []

    async def apply(self, state, subject, ops, *, op_id, origin):
        self.applied_under.append(current_state_context())
        return await super().apply(state, subject, ops, op_id=op_id, origin=origin)


async def _bound(opened: Any) -> BoundInput:
    assert opened.binding is not None
    return BoundInput(opened.binding, opened.input)


async def test_updates_apply_over_the_turn_s_value_on_the_address_s_thread(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    states = _wired(monkeypatch, _binding(updates=[_LAST]), target_kind=target_kind)
    await _seed(_client("m1", T, status="pending", target=None))
    opened = await opened_route_turn(_opening("m1", "hi"))

    await (await _bound(opened)).apply_updates(fake_app(states), {"status": "open"}, input_id="in-1")

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert state == "status"
    assert (subject.kind, subject.key) == ("thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "hi"}}]


async def test_an_update_with_no_op_id_is_keyed_by_the_input_and_its_place_in_the_binding(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    states = _wired(monkeypatch, _binding(updates=[_LAST, _LAST]), target_kind=target_kind)
    await _seed(_client("m1", T, status="pending", target=None))
    bound = await _bound(await opened_route_turn(_opening("m1", "hi")))

    await bound.apply_updates(fake_app(states), "the answer", input_id="in-1")
    await bound.apply_updates(fake_app(states), "the answer", input_id="in-1")

    keys = [op_id for _, _, _, op_id, _ in states.apply_calls]
    assert keys == [f"tai42:park-binding:session-input:in-1:{place}" for place in (0, 1)] * 2


async def test_a_failed_update_is_the_binding_s_failure(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    states = _wired(
        monkeypatch, _binding(updates=[StateUpdate(jq=TemplatedText(content="error"))]), target_kind=target_kind
    )
    await _seed(_client("m1", T, status="pending", target=None))
    bound = await _bound(await opened_route_turn(_opening("m1", "hi")))

    with pytest.raises(InputBindingError, match="update failed"):
        await bound.apply_updates(fake_app(states), "the answer", input_id="in-1")
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_turn_taken_up_applies_the_stored_binding_and_input_under_the_stored_context_with_its_route_gone(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    configs = _Configs(
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")], updates=[_LAST])
    )
    states = _ContextStates(record={"note": "n1"})
    manager = FakeManager(_session_route(target_kind))
    _wire(monkeypatch, serve_stores(manager, target_configs=configs))
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    await _seed(_client("m1", T, status="pending", target=None))
    opened = await opened_route_turn(_opening("m1", "hi"))
    await opened.hand()
    assert opened.binding is not None
    stored = InputBinding.model_validate(opened.binding.model_dump(mode="json"))
    shaped = ShapedInput.model_validate(opened.input.model_dump(mode="json"))
    configs._binding = None
    states._record = {"note": "n2"}
    await manager.delete_route("line")

    await BoundInput(stored, shaped).apply_updates(fake_app(states), {"status": "open"}, input_id="in-1")

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert (state, subject.kind, subject.key) == ("status", "thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "n1"}}]
    assert states.applied_under == [stored.state_context]
    assert (outermost_run(), current_state_context()) == (True, None)


@pytest.mark.parametrize(
    ("updates", "holds"),
    [pytest.param([_LAST], False, id="no update held"), pytest.param([_LAST, _HELD], True, id="one held")],
)
async def test_an_input_bound_holds_an_update_for_its_reply_only_where_one_is_on_outcome(
    conversations_env, monkeypatch, target_kind, updates, holds
):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=updates), target_kind=target_kind)
    await _seed(_delivered("m1", T))

    bound = await _bound(await opened_route_turn(_opening("m1", "hi")))

    assert bound.holds_outcome_updates is holds


def _settles(monkeypatch) -> list[tuple[str, list[str]]]:
    """Each settle of what a turn held: its turn and the replies it read."""
    settled: list[tuple[str, list[str]]] = []

    async def settle(turn_id: str, read_replies: Callable[[], Awaitable[list[ConversationRecord]]]) -> None:
        settled.append((turn_id, [reply.message_id for reply in await read_replies()]))

    monkeypatch.setattr(route_turn_module, "settle_replied_turn_writes", settle)
    return settled


async def test_a_settle_reads_the_turn_s_replies(route, monkeypatch):
    await _seed(_delivered("m1", T), _reply("r1", T + 1, turn="m1"))
    settled = _settles(monkeypatch)

    await RouteTurns().settle("m1", ["r1"])

    assert settled == [("m1", ["r1"])]


async def _failing_load(self: ConversationRecordStore, message_ids: Any) -> list[ConversationRecord]:
    raise ConnectionError("the record store went away")


async def test_a_settle_whose_replies_cannot_be_read_is_logged(route, monkeypatch, caplog):
    await _seed(_delivered("m1", T), _reply("r1", T + 1, turn="m1"))
    monkeypatch.setattr(ConversationRecordStore, "load_records", _failing_load)

    with caplog.at_level(logging.ERROR):
        await RouteTurns().settle("m1", ["r1"])

    assert "were not settled" in caplog.text


def test_the_lines_of_a_record_read_as_the_participant_saw_them():
    record = _client("m1", T, status="error", target=("tool", "echo"), target_action="started")
    unseen = unseen_module.ThreadUnseen(records=[record], truncated=False, target=("session", SESSION))

    assert unseen.memory_lines() == [
        unseen_module.MemoryLine("m1", "user", "text m1"),
        unseen_module.MemoryLine("m1", "assistant", "line m1"),
    ]


# -- the cost: the store's reads and writes of a turn ------------------------------------------------


class _Costs:
    """The route-record store's calls a turn makes, counted: writes of its record, records its read walked, reply reads,
    and the session's queue queries."""

    def __init__(self, monkeypatch) -> None:
        self.handed = self.taken_back = self.walked = self.reply_reads = self.queue_queries = 0
        store = ConversationRecordStore
        mark, take_back, walk, load = (
            store.mark_turn_handed,
            store.take_back_turn_handed,
            store.iter_thread_records,
            store.load_records,
        )

        async def counted_mark(this, *args: Any, **kwargs: Any) -> None:
            self.handed += 1
            await mark(this, *args, **kwargs)

        async def counted_take_back(this, *args: Any, **kwargs: Any) -> bool:
            self.taken_back += 1
            return await take_back(this, *args, **kwargs)

        async def counted_walk(this, *args: Any, **kwargs: Any):
            async for record in walk(this, *args, **kwargs):
                self.walked += 1
                yield record

        async def counted_load(this, message_ids: Any) -> list[ConversationRecord]:
            self.reply_reads += 1
            return await load(this, message_ids)

        monkeypatch.setattr(store, "mark_turn_handed", counted_mark)
        monkeypatch.setattr(store, "take_back_turn_handed", counted_take_back)
        monkeypatch.setattr(store, "iter_thread_records", counted_walk)
        monkeypatch.setattr(store, "load_records", counted_load)

    def opening(self, message_id: str) -> RouteTurnOpening:
        async def read_queued() -> frozenset[str]:
            self.queue_queries += 1
            return frozenset()

        return RouteTurnOpening(
            session_id=SESSION,
            route_name="line",
            message_id=message_id,
            body=SessionInput(text="hi"),
            read_queued=read_queued,
            admit_media=admits_no_media,
        )

    def counts(self) -> tuple[int, int, int, int, int]:
        return self.handed, self.taken_back, self.walked, self.reply_reads, self.queue_queries


async def test_a_handed_turn_writes_its_record_once_and_queries_the_queue_once(route, monkeypatch):
    await _seed(_started("m0", T), _operator_send("o1", T + 1), _delivered("m1", T + 2))
    costs = _Costs(monkeypatch)

    opened = await opened_route_turn(costs.opening("m1"))
    await opened.hand()

    assert costs.counts() == (1, 0, 3, 0, 1)


async def test_a_turn_ending_before_its_kind_writes_nothing_and_a_take_back_writes_once_more(route, monkeypatch):
    await _seed(_started("m0", T), _delivered("m1", T + 1), _delivered("m2", T + 2))
    costs = _Costs(monkeypatch)

    await opened_route_turn(costs.opening("m1"))
    assert costs.counts()[:2] == (0, 0)

    handed = await opened_route_turn(costs.opening("m2"))
    await handed.hand()
    await RouteTurns().take_back("m2")
    assert costs.counts()[:2] == (1, 1)


async def test_the_read_walks_to_the_started_turn_and_without_one_to_its_budget(route, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 50)
    await _seed(*(_operator_send(f"o{n}", T + n) for n in range(60)), _started("m0", T + 60))
    await _seed(*(_operator_send(f"p{n}", T + 61 + n) for n in range(5)), _delivered("m1", T + 70))
    costs = _Costs(monkeypatch)
    await opened_route_turn(costs.opening("m1"))
    walked_to_the_turn = costs.walked

    await _store().delete_record(await _record("m0"))
    costs.walked = 0
    await opened_route_turn(costs.opening("m1"))

    assert (walked_to_the_turn, costs.walked) == (7, 51)


async def test_the_stamp_after_a_long_backlog_names_each_line_handed(route):
    backlog = 200
    await _seed(_started("m0", T), *(_operator_send(f"o{n}", T + 1 + n) for n in range(backlog)))
    await _seed(_delivered("m1", T + 1 + backlog))

    assert len(await _handed("m1")) == backlog

    stamp = (await _record("m1")).memory_appended
    assert stamp is not None
    assert len(stamp.lines) == backlog
