"""The route's turn around a session's turn on a route's message: its state binding and the thread's unseen lines.

Driven through :class:`RouteTurns` as the session's holder drives it — open before the turn, hand as the turn's last
step before its kind runs, close at its end — over the real record store on the faked Redis and a neutral states
facet. A session is handed, once, every line of its thread it neither produced nor received; the route's binding
injects into the session's input, which must stay one, and updates over the turn's value under the route's
conversation context.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from tai42_contract.agent_kinds import MemoryLine
from tai42_contract.conversations import ConversationRoute, TargetConversationConfig, channel_door
from tai42_contract.sessions import SessionInput
from tai42_contract.states import StateAttach, StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.models import AskSend, ConversationRecord, DeliveryStatus, MemoryAppended
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.route_turn import RouteBindingError, RouteTurnOpening, RouteTurnResuming
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools.door_run import outermost_run

from ..tools._fake_states_facet import FakeStates, fake_app
from .conftest import FakeChannel, FakeManager, _channel_route, _store, _wire, create_record, serve_stores

THREAD = "bridge:line:+15550002222"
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


def _session_route(target_name: str = SESSION) -> ConversationRoute:
    return _channel_route(target_kind="session").model_copy(update={"target_name": target_name})


@pytest.fixture
def route(conversations_env, monkeypatch):
    """A session route over the real record store on the faked Redis, its target config serving no binding."""
    conversations_env.seed_route("line")
    return _wired(monkeypatch, None)


def _wired(
    monkeypatch, binding: StateBinding | None, states: FakeStates | None = None, channel: FakeChannel | None = None
) -> FakeStates:
    states = states if states is not None else _TurnStates(record={"note": "n1"})
    _wire(monkeypatch, serve_stores(FakeManager(_session_route()), target_configs=_Configs(binding)), channel)
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    return states


def _client(
    message_id: str,
    at: float,
    *,
    status: str = "silent",
    target: tuple[str, str] | None = ("session", SESSION),
    target_action: str | None = "none",
    text: str | None = None,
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
        thread_id=THREAD,
        client_address="+15550002222",
        our_identity="+15550001111",
        provider_message_id=f"P-{message_id}",
        origin="client",
        inbound_text=text or f"text {message_id}",
        target_action=target_action if target is not None else None,  # type: ignore[arg-type]
        created_at=at,
        updated_at=at,
        **outcome,
        **target_fields,
        **over,
    )


def _reply(message_id: str, at: float, *, turn: str, session: str = SESSION) -> ConversationRecord:
    """A session's reply in its turn on ``turn``'s message."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="operator",
        caller_principal="platform:session-reply",
        turn_message_id=turn,
        target_kind="session",
        target_name=session,
        inbound_text="",
        answer_status="answered",
        answer=f"reply {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
    )


def _operator_send(message_id: str, at: float) -> ConversationRecord:
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address="+15550002222",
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


async def _seed(*records: ConversationRecord) -> None:
    for record in records:
        lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(_store(), record, intake_token=lease)


def _opening(message_id: str, text: str = "now", *, session: str = SESSION) -> RouteTurnOpening:
    return RouteTurnOpening(session_id=session, route_name="line", message_id=message_id, body=SessionInput(text=text))


async def _handed(message_id: str, *, session: str = SESSION) -> list[MemoryLine]:
    """Open the session's turn on ``message_id``'s message, hand it, close it: the lines it was handed."""
    opened = await RouteTurns().open(_opening(message_id, session=session))
    await opened.hand()
    await opened.close("done", [])
    return opened.unseen


def _lines(*pairs: tuple[str, str]) -> list[tuple[str, str]]:
    return list(pairs)


def _said(lines: list[MemoryLine]) -> list[tuple[str, str]]:
    return [(line.record_id, line.role) for line in lines]


async def _record(message_id: str) -> ConversationRecord:
    record = await _store().get_record(message_id)
    assert record is not None
    return record


# -- the thread's unseen, handed once --------------------------------------------------------------


async def test_a_session_is_handed_what_it_neither_produced_nor_received_since_its_last_turn(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _reply("r1", T + 1, turn="m1"),
        _operator_send("o1", T + 2),
        _client("m2", T + 3, target_action="none", target=("session", SESSION), status="error"),
        _client("m3", T + 4, status="pending", target=None),
    )

    lines = await _handed("m3")

    assert _said(lines) == _lines(("o1", "assistant"), ("m2", "user"), ("m2", "assistant"))
    assert [line.text for line in lines] == ["sent o1", "text m2", "line m2"]
    handed = await _record("m3")
    assert (handed.target_action, handed.unseen_pending) == ("started", [])
    assert handed.memory_appended == MemoryAppended(
        target_kind="session", target_name=SESSION, lines={"o1": ["assistant"], "m2": ["user", "assistant"]}
    )


async def test_a_session_s_own_replies_are_never_handed_to_it(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _reply("r1", T + 1, turn="m1"),
        _client("m2", T + 2, target_action="started"),
        _reply("r2", T + 3, turn="m2"),
        _client("m3", T + 4, status="pending", target=None),
    )

    assert await _handed("m3") == []


async def test_an_engine_originated_turn_s_reply_is_never_handed_to_its_session(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(monkeypatch, None, channel=FakeChannel())
    await _seed(_client("m1", T, target_action="started"), _reply("r1", T + 1, turn="m1"))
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
    await _seed(_client("m2", time.time() + 1, status="pending", target=None))

    assert await _handed("m2") == []


def _ask_send(message_id: str, at: float, *, session: str) -> ConversationRecord:
    """A session's ask to the address, as its send records it: the session's own output, in no turn."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door=channel_door("twilio"),
        thread_id=THREAD,
        client_address="+15550002222",
        our_identity="+15550001111",
        origin="send",
        sent_by="ask",
        ask=AskSend(interaction_id=f"i-{message_id}", answer_format="text", sensitive=False),
        target_kind="session",
        target_name=session,
        inbound_text="",
        answer_status="answered",
        answer=f"question {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
    )


async def test_a_session_s_own_ask_is_never_handed_to_it_and_another_session_s_is(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _ask_send("a1", T + 1, session=SESSION),
        _ask_send("a2", T + 2, session="s-2"),
        _client("m2", T + 3, status="pending", target=None),
    )

    assert _said(await _handed("m2")) == _lines(("a2", "assistant"))


async def test_a_line_handed_to_a_turn_still_pending_is_not_handed_again(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _operator_send("o1", T + 1),
        _client("m2", T + 2, status="pending", target=None),
    )
    assert _said(await _handed("m2")) == _lines(("o1", "assistant"))
    await _seed(_client("m3", T + 3, status="pending", target=None))

    assert await _handed("m3") == []


async def test_a_message_still_pending_is_handed_once_and_its_outcome_once_it_lands(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _client("m2", T + 1, status="pending", target=None),
        _client("m3", T + 2, status="pending", target=None),
    )
    assert _said(await _handed("m3")) == _lines(("m2", "user"))
    assert (await _record("m3")).unseen_pending == ["m2"]
    landed = await _store().complete_record(_client("m3", T + 2, target_action="none"))
    assert landed == 1
    failed = await _store().complete_record(_client("m2", T + 1, status="error", target=("tool", "echo")))
    assert failed == 1
    await _seed(_client("m4", T + 3, status="pending", target=None))

    assert _said(await _handed("m4")) == _lines(("m2", "assistant"))


async def test_a_new_session_of_the_address_is_handed_the_thread_back(route):
    await _seed(
        _client("m1", T, target_action="started", target=("session", "s-0")),
        _reply("r1", T + 1, turn="m1", session="s-0"),
        _client("m2", T + 2, status="pending", target=None),
    )

    lines = await _handed("m2")

    assert _said(lines) == _lines(("m1", "user"), ("r1", "assistant"))


async def test_a_route_moved_to_a_session_hands_it_the_whole_thread(route):
    await _seed(
        _client("m1", T, target_action="started", target=("tool", "echo"), status="error"),
        _client("m2", T + 1, status="pending", target=None),
    )

    assert _said(await _handed("m2")) == _lines(("m1", "user"), ("m1", "assistant"))


async def test_a_newer_message_the_session_took_awaits_its_own_turn(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _client("m2", T + 1, status="pending", target=None),
        _client("m3", T + 2, target_action="none", reply_pending=True),
    )

    assert await _handed("m2") == []
    assert (await _record("m2")).unseen_pending == []


async def test_a_handing_taken_back_leaves_the_lines_owed(route):
    await _seed(
        _client("m1", T, target_action="started"),
        _operator_send("o1", T + 1),
        _client("m2", T + 2, status="pending", target=None),
    )
    await _handed("m2")

    await RouteTurns().take_back("m2")

    taken_back = await _record("m2")
    assert (taken_back.target_action, taken_back.unseen_pending, taken_back.memory_appended) == (None, None, None)
    await _seed(_client("m3", T + 3, status="pending", target=None))
    assert _said(await _handed("m3")) == _lines(("o1", "assistant"), ("m2", "user"))


async def test_a_handing_outlives_the_route_turn_s_completion(route):
    await _seed(_client("m1", T, status="pending", target=None))
    await _handed("m1")

    assert await _store().complete_record(_client("m1", T, target_action="none", reply_pending=True)) == 1

    completed = await _record("m1")
    assert (completed.target_action, completed.target_kind, completed.target_name) == ("started", "session", SESSION)
    assert completed.unseen_pending == []
    assert "memory_appended" not in completed.caller_view()


async def test_taking_back_a_gone_record_is_logged(route, caplog):
    with caplog.at_level(logging.WARNING):
        await RouteTurns().take_back("gone")

    assert "record gone is gone" in caplog.text


async def test_handing_a_gone_record_raises(route):
    await _seed(_client("m1", T, status="pending", target=None))
    opened = await RouteTurns().open(_opening("m1"))
    await _store().delete_record(await _record("m1"))

    with pytest.raises(RuntimeError, match="is gone"):
        await opened.hand()
    await opened.close(None, [])


async def test_an_unseen_read_that_fails_fails_the_opening_and_closes_its_scope(route, monkeypatch):
    await _seed(_client("m1", T, status="pending", target=None))

    async def failing(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("the record store went away")

    monkeypatch.setattr(route_turn_module, "read_unseen", failing)

    with pytest.raises(ConnectionError, match="went away"):
        await RouteTurns().open(_opening("m1"))
    assert outermost_run() is True
    assert current_state_context() is None


@pytest.mark.parametrize("gone", ["route", "record"])
async def test_an_opening_on_a_gone_route_or_record_raises(route, conversations_env, gone):
    await _seed(_client("m1", T, status="pending", target=None))
    opening = _opening("m1")
    if gone == "route":
        opening = RouteTurnOpening(session_id=SESSION, route_name="gone", message_id="m1", body=opening.body)
    else:
        opening = _opening("missing")

    with pytest.raises(LookupError, match="no longer exists"):
        await RouteTurns().open(opening)


# -- the route's state binding ----------------------------------------------------------------------

_LAST = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: {out: ., said: $input.text}}]'))


def _binding(**attach: Any) -> StateBinding:
    attach.setdefault("state", "status")
    return StateBinding(states=[StateAttach(**attach)])


async def test_an_injection_writes_the_session_s_input(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    states = _wired(
        monkeypatch, _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")])
    )
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.close(None, [])

    assert opened.input == SessionInput(text="n1")
    ((_, subject),) = states.read_calls
    assert (subject.kind, subject.key) == ("thread", THREAD)


@pytest.mark.parametrize(
    ("into", "record"),
    [
        pytest.param("context", {"note": "n1"}, id="another field"),
        pytest.param("text", {"note": 7}, id="text not a string"),
    ],
)
async def test_an_injection_that_leaves_no_session_input_fails_the_opening(
    conversations_env, monkeypatch, into, record
):
    conversations_env.seed_route("line")
    _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into=into)]),
        _TurnStates(record=record),
    )
    await _seed(_client("m1", T, status="pending", target=None))

    with pytest.raises(RouteBindingError, match="left no session input"):
        await RouteTurns().open(_opening("m1", "hi"))
    assert outermost_run() is True
    assert (await _record("m1")).target_action is None


async def test_a_failed_injection_fails_the_opening(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(
        monkeypatch,
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note | error"), into="text")]),
    )
    await _seed(_client("m1", T, status="pending", target=None))

    with pytest.raises(RouteBindingError, match="injection failed"):
        await RouteTurns().open(_opening("m1", "hi"))


async def test_updates_apply_over_the_turn_s_value_on_the_address_s_thread(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    states = _wired(monkeypatch, _binding(updates=[_LAST]))
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.close({"status": "open"}, [])

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert state == "status"
    assert (subject.kind, subject.key) == ("thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "hi"}}]


async def test_a_turn_that_did_not_end_clean_applies_no_update(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    states = _wired(monkeypatch, _binding(updates=[_LAST]))
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.close(None, [])

    assert states.apply_calls == []
    assert states.enqueue_batch_calls == []


async def test_a_failed_update_is_the_binding_s_failure(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=[StateUpdate(jq=TemplatedText(content="error"))]))
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await RouteTurns().open(_opening("m1", "hi"))

    with pytest.raises(RouteBindingError, match="update failed"):
        await opened.close("the answer", [])
    assert outermost_run() is True


async def test_the_turn_s_span_is_the_route_s_run_and_its_conversation_context(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(monkeypatch, None)
    await _seed(_client("m1", T, status="pending", target=None))

    opened = await RouteTurns().open(_opening("m1", "hi"))
    context = current_state_context()
    nested = outermost_run()
    await opened.close("done", [])

    assert context is not None
    assert (context.door, context.thread, context.turn_id) == ("channel:twilio", THREAD, "m1")
    assert nested is False
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_bound_turn_settles_what_it_held_on_its_replies(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=[_LAST]))
    await _seed(_client("m1", T, status="pending", target=None), _reply("r1", T + 1, turn="m1"))
    settled: list[tuple[str, list[str]]] = []

    async def settle(turn_id: str, read_replies: Callable[[], Awaitable[list[ConversationRecord]]]) -> None:
        settled.append((turn_id, [reply.message_id for reply in await read_replies()]))

    monkeypatch.setattr(route_turn_module, "settle_replied_turn_writes", settle)

    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.close("the answer", ["r1"])

    assert settled == [("m1", ["r1"])]


async def test_an_unbound_or_unclean_turn_settles_nothing(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=[_LAST]))
    await _seed(_client("m1", T, status="pending", target=None))
    settled: list[str] = []

    async def settle(turn_id: str, read_replies: Callable[[], Awaitable[list[ConversationRecord]]]) -> None:
        settled.append(turn_id)

    monkeypatch.setattr(route_turn_module, "settle_replied_turn_writes", settle)

    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.close(None, [])

    assert settled == []


async def _failing_load(self: ConversationRecordStore, message_ids: Any) -> list[ConversationRecord]:
    raise ConnectionError("the record store went away")


async def test_a_settle_whose_replies_cannot_be_read_is_logged_and_the_close_goes_on(
    conversations_env, monkeypatch, caplog
):
    conversations_env.seed_route("line")
    states = _wired(monkeypatch, _binding(updates=[_LAST]))
    await _seed(_client("m1", T, status="pending", target=None), _reply("r1", T + 1, turn="m1"))
    opened = await RouteTurns().open(_opening("m1", "hi"))
    monkeypatch.setattr(ConversationRecordStore, "load_records", _failing_load)

    with caplog.at_level(logging.ERROR):
        await opened.close("the answer", ["r1"])

    assert len(states.apply_calls) == 1
    assert "were not settled" in caplog.text
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_failed_update_stays_the_close_s_failure_when_its_replies_cannot_be_read(
    conversations_env, monkeypatch
):
    conversations_env.seed_route("line")
    _wired(monkeypatch, _binding(updates=[StateUpdate(jq=TemplatedText(content="error"))]))
    await _seed(_client("m1", T, status="pending", target=None))
    opened = await RouteTurns().open(_opening("m1", "hi"))
    monkeypatch.setattr(ConversationRecordStore, "load_records", _failing_load)

    with pytest.raises(RouteBindingError, match="update failed"):
        await opened.close("the answer", ["r1"])
    assert (outermost_run(), current_state_context()) == (True, None)


# -- a turn another holder takes up ------------------------------------------------------------------


def _resuming(message_id: str) -> RouteTurnResuming:
    return RouteTurnResuming(session_id=SESSION, route_name="line", message_id=message_id)


async def test_a_turn_taken_up_applies_the_binding_and_input_its_handing_captured(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    configs = _Configs(
        _binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")], updates=[_LAST])
    )
    states = _TurnStates(record={"note": "n1"})
    _wire(monkeypatch, serve_stores(FakeManager(_session_route()), target_configs=configs))
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    await _seed(_client("m1", T, status="pending", target=None))
    opened = await RouteTurns().open(_opening("m1", "hi"))
    await opened.hand()
    await opened.close(None, [])
    configs._binding = None
    states._record = {"note": "n2"}

    resumed = await RouteTurns().resume(_resuming("m1"))
    context = current_state_context()
    nested = outermost_run()
    await resumed.close({"status": "open"}, [])

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert (state, subject.kind, subject.key) == ("status", "thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "n1"}}]
    assert context is not None
    assert (context.door, context.thread, context.turn_id) == ("channel:twilio", THREAD, "m1")
    assert nested is False
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_turn_taken_up_on_an_unbound_route_applies_nothing(route):
    await _seed(_client("m1", T, status="pending", target=None))
    await _handed("m1")

    resumed = await RouteTurns().resume(_resuming("m1"))
    await resumed.close("the answer", [])

    assert route.apply_calls == []
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_taking_up_a_turn_whose_message_was_never_handed_raises(route):
    await _seed(_client("m1", T, status="pending", target=None))

    with pytest.raises(LookupError, match="never handed"):
        await RouteTurns().resume(_resuming("m1"))
    assert (outermost_run(), current_state_context()) == (True, None)


def test_the_memory_line_of_a_record_reads_as_the_participant_saw_it():
    record = _client("m1", T, status="error", target=("tool", "echo"), target_action="started")
    unseen = unseen_module.ThreadUnseen(records=[record], truncated=False, target=("session", SESSION))

    assert unseen.memory_lines() == [
        MemoryLine(record_id="m1", role="user", text="text m1"),
        MemoryLine(record_id="m1", role="assistant", text="line m1"),
    ]
