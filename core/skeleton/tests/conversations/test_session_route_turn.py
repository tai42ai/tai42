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
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import pytest
from tai42_contract.conversations import AnswerPart
from tai42_contract.interactions import MEDIA_ROUTE_PREFIX, MediaItem, MediaKind
from tai42_contract.media_formats import ConversionLine
from tai42_contract.states import StateBinding, StateInjection, StateUpdate
from tai42_contract.template import TemplatedText

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import route_turn as route_turn_module
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.conversations.models import ConversationRecord, MemoryAppended
from tai42_skeleton.conversations.persons import PairingTarget
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.route_turn import RouteTurns
from tai42_skeleton.conversations.session_replies import send_session_reply
from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn import accessors
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.interactions import served_media as served_media_module
from tai42_skeleton.interactions.settings import InteractionsSettings
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding, InputBindingError
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.route_turn import RouteTurnOpening
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.tools.door_run import outermost_run

from .._fakes.settled_attaches import settled
from ..tools._fake_states_facet import fake_app
from .conftest import (
    FakeChannel,
    FakeManager,
    _store,
    _wire,
    media_meta_on_fakeredis,
    opened_route_turn,
    put_media_meta,
    serve_stores,
)
from .pairing_harness import person_store, seed_linked_person
from .session_route_wiring import (
    SESSION,
    MediaAdmission,
    TargetConfigs,
    TurnStates,
    admitting,
    alice_s_upload,
    bound_input,
    client_message,
    delivered_message,
    operator_line,
    operator_send,
    recorded_settles,
    said,
    serve_media,
    session_reply,
    session_route,
    started_message,
    state_binding,
    stored_record,
    turn_opening,
    wire_session_route,
)
from .thread_records import THREAD, THREAD_BASE_EPOCH, seed, send_record

OTHER_THREAD = "bridge:line:+15550003333"


@pytest.fixture(params=["agent", "session"])
def target_kind(request) -> str:
    """The route's target kind: every case holds on an agent- and on a session-targeted route."""
    return request.param


@pytest.fixture
def route(conversations_env, monkeypatch, target_kind):
    """The route over the real record store on the faked Redis, its target config serving no binding."""
    conversations_env.seed_route("line")
    return wire_session_route(monkeypatch, session_route(target_kind))


async def _handed(message_id: str, *, session: str = SESSION, queued: Iterable[str] = ()) -> list[tuple[str, str]]:
    """Open the session's turn on ``message_id``'s message and hand it: the lines it was handed."""
    opened = await opened_route_turn(turn_opening(message_id, session=session, queued=queued))
    await opened.hand()
    return said(opened.input.unseen)


async def _dropped(message_id: str, at: float) -> None:
    """``message_id``'s input dropped with the ``unavailable`` line its sender reads; its record written no further."""
    await seed(operator_line(f"u-{message_id}", at))


# -- the thread's unseen, handed once --------------------------------------------------------------


async def test_a_session_is_handed_what_it_neither_wrote_nor_was_handed_since_its_last_turn(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
        operator_line("e2", THREAD_BASE_EPOCH + 4),
        client_message("m3", THREAD_BASE_EPOCH + 5, status="error", target=None),
        send_record("n1", THREAD_BASE_EPOCH + 6),
        delivered_message("m4", THREAD_BASE_EPOCH + 7),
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
    handed = await stored_record("m4")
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
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        operator_line("re", THREAD_BASE_EPOCH + 3, session=SESSION),
        send_record("a1", THREAD_BASE_EPOCH + 4, session=SESSION),
        session_reply("r2", THREAD_BASE_EPOCH + 5, turn="m1"),
        delivered_message("m2", THREAD_BASE_EPOCH + 6),
    )

    assert await _handed("m2") == [("assistant", "sent o1")]


async def test_a_turn_that_failed_after_its_kind_ran_hands_its_error_line_and_not_its_message(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        operator_line("e1", THREAD_BASE_EPOCH + 1),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )

    assert await _handed("m2") == [("assistant", "line e1")]


async def test_a_message_waiting_on_the_queue_is_never_handed_and_runs_as_its_own_input(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )

    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert (await stored_record("m2")).unseen_pending == ["m1"]
    assert await _handed("m1") == []


async def test_a_newer_message_waiting_on_the_queue_is_neither_handed_nor_left_pending(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        delivered_message("m2", THREAD_BASE_EPOCH + 1),
        delivered_message("m3", THREAD_BASE_EPOCH + 2),
    )

    assert await _handed("m2", queued=["m3"]) == []
    assert (await stored_record("m2")).unseen_pending == []


async def test_a_message_at_intake_is_not_handed_and_refused_it_is_handed_with_its_refusal_line(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        client_message("m1", THREAD_BASE_EPOCH + 1, status="pending", target=None),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )
    assert await _handed("m2") == []
    assert (await stored_record("m2")).unseen_pending == ["m1"]

    assert await _store().complete_record(client_message("m1", THREAD_BASE_EPOCH + 1, status="error", target=None)) == 1
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 3))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line m1")]


async def test_a_line_written_while_two_inputs_wait_is_handed_once_over_three_turns_in_record_order(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )

    assert await _handed("m1", queued=["m2"]) == [("assistant", "sent o1")]
    assert await _handed("m2") == []
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 4))
    assert await _handed("m3") == []


async def test_an_engine_originated_turn_s_reply_is_never_handed_to_its_session(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route(target_kind), channel=FakeChannel())
    await seed(started_message("m1", THREAD_BASE_EPOCH), session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"))
    await send_session_reply(
        SessionReply(
            reply_id=f"session-{SESSION}-9",
            route_name="line",
            address="+15550002222",
            text="woke up",
            inbound_kind="message",
            engine_originated=True,
            session_id=SESSION,
        )
    )
    await seed(delivered_message("m2", time.time() + 1))

    assert await _handed("m2") == []


async def test_a_session_s_own_ask_is_never_handed_to_it_and_another_session_s_is(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        send_record("a1", THREAD_BASE_EPOCH + 1, session=SESSION),
        send_record("a2", THREAD_BASE_EPOCH + 2, session="s-2"),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )

    assert await _handed("m2") == [("assistant", "sent a2")]


async def test_a_line_written_while_two_inputs_wait_is_handed_once_over_three_turns_in_the_opposite_order(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )

    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert await _handed("m1") == []
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 4))
    assert await _handed("m3") == []


async def test_in_the_opposite_order_the_older_input_dropped_is_handed_once_with_its_line(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    await _dropped("m1", THREAD_BASE_EPOCH + 4)
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 5))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line u-m1")]
    await seed(delivered_message("m4", THREAD_BASE_EPOCH + 6))
    assert await _handed("m4") == []


async def test_in_the_opposite_order_the_older_input_s_turn_taken_back_hands_its_message_once(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    assert await _handed("m1") == []
    await RouteTurns().take_back("m1")
    await seed(operator_line("e1", THREAD_BASE_EPOCH + 4), delivered_message("m3", THREAD_BASE_EPOCH + 5))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line e1")]
    await seed(delivered_message("m4", THREAD_BASE_EPOCH + 6))
    assert await _handed("m4") == []


async def test_a_message_another_target_still_runs_waits_and_is_read_again_once_it_ends(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        client_message("m1", THREAD_BASE_EPOCH + 1, status="pending", target=("tool", "echo")),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )
    assert await _handed("m2") == []
    assert (await stored_record("m2")).unseen_pending == ["m1"]

    await _store().complete_record(
        client_message("m1", THREAD_BASE_EPOCH + 1, status="error", target=("tool", "echo"), target_action="started")
    )
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 3))

    assert await _handed("m3") == [("user", "text m1"), ("assistant", "line m1")]


async def test_a_new_session_of_the_address_is_handed_the_thread_back(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH, session="s-0"),
        session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1", session="s-0"),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )

    assert await _handed("m2") == [("user", "text m1"), ("assistant", "reply r1")]


async def test_a_session_that_started_no_turn_of_the_thread_reads_it_back_within_the_budget(route, monkeypatch, caplog):
    await seed(
        client_message("m1", THREAD_BASE_EPOCH, status="error", target=("tool", "echo"), target_action="started"),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        operator_send("o2", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)

    with caplog.at_level(logging.WARNING):
        lines = await _handed("m2")

    assert lines == [("assistant", "sent o1"), ("assistant", "sent o2")]
    assert "reached its budget" in caplog.text


async def test_each_address_of_one_session_is_handed_its_own_thread_and_its_turn_ends_no_other_s_read(route):
    await seed(
        started_message("a0", THREAD_BASE_EPOCH),
        operator_send("oa", THREAD_BASE_EPOCH + 1),
        started_message("b0", THREAD_BASE_EPOCH + 2, thread=OTHER_THREAD),
        operator_send("ob", THREAD_BASE_EPOCH + 3, thread=OTHER_THREAD),
        client_message("mb", THREAD_BASE_EPOCH + 4, target=None, thread=OTHER_THREAD),
        delivered_message("a1", THREAD_BASE_EPOCH + 5),
        delivered_message("b1", THREAD_BASE_EPOCH + 6, thread=OTHER_THREAD),
    )

    assert await _handed("a1") == [("assistant", "sent oa")]
    assert await _handed("b1") == [("assistant", "sent ob"), ("user", "text mb")]


async def test_a_manual_period_s_message_and_the_operator_s_send_reach_that_address_s_next_turn(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        client_message("mm", THREAD_BASE_EPOCH + 1, target=None),
        operator_send("om", THREAD_BASE_EPOCH + 2),
        started_message("b0", THREAD_BASE_EPOCH + 3, thread=OTHER_THREAD),
        delivered_message("m1", THREAD_BASE_EPOCH + 4),
        delivered_message("b1", THREAD_BASE_EPOCH + 5, thread=OTHER_THREAD),
    )

    assert await _handed("m1") == [("user", "text mm"), ("assistant", "sent om")]
    assert await _handed("b1") == []


async def test_a_handing_taken_back_leaves_the_message_and_the_lines_owed(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )
    await _handed("m2")

    await RouteTurns().take_back("m2")

    taken_back = await stored_record("m2")
    assert (taken_back.target_action, taken_back.unseen_pending, taken_back.memory_appended) == ("none", None, None)
    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 3))
    assert await _handed("m3") == [("assistant", "sent o1"), ("user", "text m2")]


async def test_a_take_back_made_again_by_the_next_holder_leaves_the_message_and_the_lines_owed_once(route):
    await seed(
        started_message("m1", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )
    await _handed("m2")

    await RouteTurns().take_back("m2")
    await RouteTurns().take_back("m2")

    await seed(delivered_message("m3", THREAD_BASE_EPOCH + 3))
    assert await _handed("m3") == [("assistant", "sent o1"), ("user", "text m2")]
    await seed(delivered_message("m4", THREAD_BASE_EPOCH + 4))
    assert await _handed("m4") == []


async def test_the_last_turn_s_take_back_leaves_the_turn_before_it_in_force(route):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        operator_send("o1", THREAD_BASE_EPOCH + 2),
        delivered_message("m2", THREAD_BASE_EPOCH + 3),
    )
    assert await _handed("m2", queued=["m1"]) == [("assistant", "sent o1")]
    await seed(operator_send("o2", THREAD_BASE_EPOCH + 4), delivered_message("m3", THREAD_BASE_EPOCH + 5))
    assert await _handed("m3", queued=["m1"]) == [("assistant", "sent o2")]

    await RouteTurns().take_back("m3")
    await seed(delivered_message("m4", THREAD_BASE_EPOCH + 6))

    assert await _handed("m4", queued=["m1"]) == [("assistant", "sent o2"), ("user", "text m3")]
    assert (await stored_record("m4")).unseen_pending == ["m1"]


async def test_a_handing_outlives_the_route_turn_s_completion(route):
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    await _handed("m1")

    assert await _store().complete_record(delivered_message("m1", THREAD_BASE_EPOCH)) == 1

    completed = await stored_record("m1")
    assert (completed.target_action, completed.target_kind, completed.target_name) == ("started", "session", SESSION)
    assert completed.unseen_pending == []
    assert "memory_appended" not in completed.caller_view()


async def test_taking_back_a_gone_record_is_logged(route, caplog):
    with caplog.at_level(logging.WARNING):
        await RouteTurns().take_back("gone")

    assert "record gone is gone" in caplog.text


async def test_handing_a_gone_record_raises(route):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    opened = await opened_route_turn(turn_opening("m1"))
    await _store().delete_record(await stored_record("m1"))

    with pytest.raises(RuntimeError, match="is gone"):
        await opened.hand()


@pytest.mark.parametrize("failing", ["read_session_unseen", "read_queued"])
async def test_an_unseen_read_that_fails_fails_the_opening_and_leaves_no_scope(route, monkeypatch, failing):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    async def fails(*args: Any, **kwargs: Any) -> frozenset[str]:
        raise ConnectionError("the store went away")

    opening = turn_opening("m1")
    if failing == "read_queued":
        opening = replace(opening, read_queued=fails)
    else:
        monkeypatch.setattr(route_turn_module, failing, fails)

    with pytest.raises(ConnectionError, match="went away"):
        await opened_route_turn(opening)
    assert outermost_run() is True
    assert current_state_context() is None


@pytest.mark.parametrize("gone", ["route", "record"])
async def test_an_opening_on_a_gone_route_or_record_raises(route, conversations_env, gone):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    opening = replace(turn_opening("m1"), route_name="gone") if gone == "route" else turn_opening("missing")

    with pytest.raises(LookupError, match="no longer exists"):
        await opened_route_turn(opening)


# -- the route's state binding ----------------------------------------------------------------------

_LAST = StateUpdate(jq=TemplatedText(content='[{op: "set", path: ["last"], value: {out: ., said: $input.text}}]'))


async def test_an_injection_writes_the_session_s_input(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    binding = state_binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")])
    states = wire_session_route(monkeypatch, session_route(target_kind), binding=binding)
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input == ShapedInput(text="n1")
    assert opened.shaped == opened.input
    ((_, subject),) = states.read_calls
    assert opened.binding is not None
    assert opened.binding.attaches == settled(binding, subject, owner="svc")
    assert (subject.kind, subject.key) == ("thread", THREAD)


async def test_the_lines_are_read_before_the_binding_whose_injections_read_and_write_the_whole_input(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    injection = '"\\(.note): \\($input.text) after \\($input.unseen | map(.content) | join(", "))"'
    wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(input_injections=[StateInjection(jq=TemplatedText(content=injection), into="text")]),
    )
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input == ShapedInput(
        text="n1: hi after sent o1", unseen=[ShapedLine(role="assistant", content="sent o1")]
    )


async def test_a_route_with_no_binding_shapes_nothing_the_record_stores(route):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert (opened.input, opened.shaped, opened.binding) == (ShapedInput(text="hi"), None, None)


async def test_the_opened_turn_carries_the_route_s_name_lines_and_owner_read_once_with_the_route(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    lines = [ConversionLine(from_format="application/pdf", to_format="text/plain")]
    wire_session_route(
        monkeypatch, session_route(target_kind).model_copy(update={"conversions": lines, "owner": "bob"})
    )
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))
    reads: list[str] = []
    get_route = FakeManager.get_route

    async def counted(self: FakeManager, name: str):
        reads.append(name)
        return await get_route(self, name)

    monkeypatch.setattr(FakeManager, "get_route", counted)

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert (opened.route_name, opened.conversions, opened.route_owner) == ("line", lines, "bob")
    assert reads == ["line"]


async def test_the_opened_turn_of_a_route_with_no_line_carries_none(route):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH))

    assert (await opened_route_turn(turn_opening("m1", "hi"))).conversions == []


async def test_a_binding_naming_no_subject_keeps_one_record_per_address_s_thread_whatever_its_session(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    states = wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")]),
    )
    await seed(
        delivered_message("a1", THREAD_BASE_EPOCH),
        delivered_message("a2", THREAD_BASE_EPOCH + 1),
        delivered_message("b1", THREAD_BASE_EPOCH + 2, thread=OTHER_THREAD),
    )

    for message_id, session in (("a1", SESSION), ("a2", "s-2"), ("b1", SESSION)):
        await opened_route_turn(turn_opening(message_id, "hi", session=session))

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
    wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into=into)]),
        states=TurnStates(record=record),
    )
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    with pytest.raises(InputBindingError, match="left an input of another shape"):
        await opened_route_turn(turn_opening("m1", "hi"))
    assert (outermost_run(), current_state_context()) == (True, None)
    assert (await stored_record("m1")).target_action is None


async def test_a_failed_injection_fails_the_opening(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(
            input_injections=[StateInjection(jq=TemplatedText(content=".note | error"), into="text")]
        ),
    )
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    with pytest.raises(InputBindingError, match="injection failed"):
        await opened_route_turn(turn_opening("m1", "hi"))
    assert (outermost_run(), current_state_context()) == (True, None)


# Stored media ids, each the 43 characters the platform mints: the message's own, and one an injection adds.
_SENT, _INJECTED = (f"{name}{'a' * (43 - len(name))}" for name in ("sent-1", "injected-1"))


def _injecting_files(monkeypatch, target_kind: str, files: list[str]) -> None:
    wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(
            input_injections=[StateInjection(jq=TemplatedText(content=".files"), into="attachments")]
        ),
        states=TurnStates(record={"files": files}),
    )


def _sent_with_file(message_id: str, admission: MediaAdmission) -> RouteTurnOpening:
    opening = admitting(turn_opening(message_id, "hi"), admission)
    return replace(opening, body=opening.body.model_copy(update={"attachments": [_SENT]}))


async def test_a_media_an_injection_adds_is_admitted_as_the_input_act_admits_it(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    _injecting_files(monkeypatch, target_kind, [_SENT, _INJECTED])
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    admission = MediaAdmission(monkeypatch)

    opened = await opened_route_turn(_sent_with_file("m1", admission))

    assert opened.input == ShapedInput(text="hi", attachments=[_SENT, _INJECTED])
    assert admission.calls == [[_INJECTED]]


async def test_a_media_an_injection_adds_that_the_input_act_refuses_fails_the_opening(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    _injecting_files(monkeypatch, target_kind, [_INJECTED])
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    admission = MediaAdmission(monkeypatch, held=False)

    with pytest.raises(InputBindingError, match=f"does not take: media {_INJECTED} is unknown"):
        await opened_route_turn(_sent_with_file("m1", admission))
    assert admission.calls == [[_INJECTED]]


async def test_the_principal_s_pending_upload_an_injection_adds_fails_the_opening_and_is_left_as_it_was(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    _injecting_files(monkeypatch, target_kind, [_INJECTED])
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    async with media_meta_on_fakeredis(monkeypatch):
        store = InboundMediaMetaStore(ConversationsSettings())
        horizon = await alice_s_upload(store, _INJECTED)
        serve_media(monkeypatch, store)
        with pytest.raises(
            InputBindingError, match=f"does not take: media {_INJECTED} is a pending upload no record holds"
        ):
            await opened_route_turn(turn_opening("m1", "hi"))
        meta = await store.get(_INJECTED)
        assert meta is not None
        assert (meta.pending, meta.claims, await store.score(_INJECTED)) == (True, (), horizon)


async def test_an_injection_that_leaves_an_empty_input_fails_the_opening(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")]),
        states=TurnStates(record={"note": None}),
    )
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    with pytest.raises(InputBindingError, match="does not take: empty input"):
        await opened_route_turn(turn_opening("m1", "hi"))


async def test_the_binding_runs_under_the_route_s_conversation_context_stored_with_it(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route(target_kind), binding=state_binding(updates=[_LAST]))
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.binding is not None
    context = opened.binding.state_context
    assert (context.door, context.thread, context.turn_id) == ("channel:twilio", THREAD, "m1")
    assert context.candidates is not None
    assert (context.candidates.target_kind, context.candidates.target_name) == (
        target_kind,
        session_route(target_kind).target_name,
    )
    assert (outermost_run(), current_state_context()) == (True, None)


class _ContextStates(TurnStates):
    """The neutral states facet, recording the ambient context each apply runs under."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.applied_under: list[Any] = []

    async def apply(self, state, subject, ops, *, op_id, origin):
        self.applied_under.append(current_state_context())
        return await super().apply(state, subject, ops, op_id=op_id, origin=origin)


async def test_updates_apply_over_the_turn_s_value_on_the_address_s_thread(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    states = wire_session_route(monkeypatch, session_route(target_kind), binding=state_binding(updates=[_LAST]))
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    opened = await opened_route_turn(turn_opening("m1", "hi"))

    await bound_input(opened).apply_updates(fake_app(states), {"status": "open"}, input_id="in-1", answers_reply=True)

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert state == "status"
    assert (subject.kind, subject.key) == ("thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "hi"}}]


async def test_an_input_s_updates_applied_twice_are_written_once(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    states = wire_session_route(monkeypatch, session_route(target_kind), binding=state_binding(updates=[_LAST, _LAST]))
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    bound = bound_input(await opened_route_turn(turn_opening("m1", "hi")))

    await bound.apply_updates(fake_app(states), "the answer", input_id="in-1", answers_reply=True)
    await bound.apply_updates(fake_app(states), "the answer", input_id="in-1", answers_reply=True)

    assert len(states.apply_calls) == 2


async def test_a_failed_update_is_the_binding_s_failure(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    states = wire_session_route(
        monkeypatch,
        session_route(target_kind),
        binding=state_binding(updates=[StateUpdate(jq=TemplatedText(content="error"))]),
    )
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    bound = bound_input(await opened_route_turn(turn_opening("m1", "hi")))

    with pytest.raises(InputBindingError, match="update failed"):
        await bound.apply_updates(fake_app(states), "the answer", input_id="in-1", answers_reply=True)
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_turn_taken_up_applies_the_stored_binding_and_input_under_the_stored_context_with_its_route_gone(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    configs = TargetConfigs(
        state_binding(
            input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")], updates=[_LAST]
        )
    )
    states = _ContextStates(record={"note": "n1"})
    manager = FakeManager(session_route(target_kind))
    _wire(monkeypatch, serve_stores(manager, target_configs=configs))
    monkeypatch.setattr(accessors, "_app", lambda: fake_app(states))
    await seed(client_message("m1", THREAD_BASE_EPOCH, status="pending", target=None))
    opened = await opened_route_turn(turn_opening("m1", "hi"))
    await opened.hand()
    assert opened.binding is not None
    stored = InputBinding.model_validate(opened.binding.model_dump(mode="json"))
    shaped = ShapedInput.model_validate(opened.input.model_dump(mode="json"))
    configs._binding = None
    states._record = {"note": "n2"}
    await manager.delete_route("line")

    await BoundInput(stored, shaped).apply_updates(
        fake_app(states), {"status": "open"}, input_id="in-1", answers_reply=True
    )

    ((state, subject, ops, _op_id, _origin),) = states.apply_calls
    assert (state, subject.kind, subject.key) == ("status", "thread", THREAD)
    assert ops == [{"op": "set", "path": ["last"], "value": {"out": {"status": "open"}, "said": "n1"}}]
    assert states.applied_under == [stored.state_context]
    assert (outermost_run(), current_state_context()) == (True, None)


async def test_a_settle_reads_the_turn_s_replies(route, monkeypatch):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH), session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"))
    settled = recorded_settles(monkeypatch)

    await RouteTurns().settle("m1", ["r1"])

    assert settled == [("m1", ["r1"])]


async def _failing_load(self: ConversationRecordStore, message_ids: Any) -> list[ConversationRecord]:
    raise ConnectionError("the record store went away")


async def test_a_settle_whose_replies_cannot_be_read_is_logged(route, monkeypatch, caplog):
    await seed(delivered_message("m1", THREAD_BASE_EPOCH), session_reply("r1", THREAD_BASE_EPOCH + 1, turn="m1"))
    monkeypatch.setattr(ConversationRecordStore, "load_records", _failing_load)

    with caplog.at_level(logging.ERROR):
        await RouteTurns().settle("m1", ["r1"])

    assert "were not settled" in caplog.text


async def test_the_lines_of_a_record_read_as_the_participant_saw_them():
    record = client_message("m1", THREAD_BASE_EPOCH, status="error", target=("tool", "echo"), target_action="started")
    unseen = await unseen_module.thread_unseen([record], truncated=False, target=("session", SESSION))

    assert unseen.lines == (
        unseen_module.MemoryLine("m1", "user", "text m1"),
        unseen_module.MemoryLine("m1", "assistant", "line m1"),
    )


# -- the cost: the store's reads and writes of a turn ------------------------------------------------


class _Costs:
    """The store calls a turn makes, counted: writes of its record, records its read walked, reply reads, the session's
    queue queries, and the media stores' reads of which of its lines' files they hold, each one round trip."""

    def __init__(self, monkeypatch) -> None:
        self.handed = self.taken_back = self.walked = self.reply_reads = self.queue_queries = self.held_reads = 0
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

        inbound_held, outbound_held = InboundMediaMetaStore.pending_states, served_media_module.stored_media_ids

        async def counted_inbound_held(this, media_ids: Any) -> dict[str, bool]:
            self.held_reads += 1
            return await inbound_held(this, media_ids)

        async def counted_outbound_held(*args: Any) -> frozenset[str]:
            self.held_reads += 1
            return await outbound_held(*args)

        monkeypatch.setattr(InboundMediaMetaStore, "pending_states", counted_inbound_held)
        monkeypatch.setattr(served_media_module, "stored_media_ids", counted_outbound_held)

    def opening(self, message_id: str) -> RouteTurnOpening:
        async def read_queued() -> frozenset[str]:
            self.queue_queries += 1
            return frozenset()

        return replace(turn_opening(message_id, "hi"), read_queued=read_queued)

    def counts(self) -> tuple[int, int, int, int, int, int]:
        return self.handed, self.taken_back, self.walked, self.reply_reads, self.queue_queries, self.held_reads


async def test_a_handed_turn_writes_its_record_once_and_queries_the_queue_once(route, monkeypatch):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )
    costs = _Costs(monkeypatch)

    opened = await opened_route_turn(costs.opening("m1"))
    await opened.hand()

    assert costs.counts() == (1, 0, 3, 0, 1, 0)


_HELD_FILES = tuple(f"held{n}{'a' * 38}" for n in range(3))
_GONE_FILE = "gone" + "a" * 39


@pytest.mark.parametrize(
    ("files", "held_reads"),
    [((), 0), (_HELD_FILES[:1], 1), (_HELD_FILES, 1), ((*_HELD_FILES, _GONE_FILE), 2)],
    ids=["no file", "one held file", "three held files", "three held files and one held nowhere"],
)
async def test_a_read_asks_each_media_store_once_which_of_its_lines_files_it_holds(
    route, monkeypatch, fake_client_ctx, files, held_reads
):
    monkeypatch.setattr(served_media_module, "client_ctx", fake_client_ctx)
    monkeypatch.setattr(served_media_module, "interactions_settings", InteractionsSettings)
    monkeypatch.setattr(served_media_module, "interactions_store_configured", lambda: True)
    async with media_meta_on_fakeredis(monkeypatch):
        media = InboundMediaMetaStore(ConversationsSettings())
        for media_id in _HELD_FILES:
            await put_media_meta(media, media_id, pending=False, bound_record_id="m1", expiry_at=time.time() + 1000)
        await seed(
            started_message("m0", THREAD_BASE_EPOCH),
            client_message(
                "m1",
                THREAD_BASE_EPOCH + 1,
                status="error",
                inbound_attachments=[MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{f}") for f in files]
                or None,
            ),
            delivered_message("m2", THREAD_BASE_EPOCH + 2),
        )
        costs = _Costs(monkeypatch)

        opened = await opened_route_turn(costs.opening("m2"))

    assert costs.held_reads == held_reads
    assert [line.attachments for line in opened.input.unseen if line.role == "user"] == [list(files[:3])]


async def test_an_operator_s_file_reaches_the_session_s_next_turn_with_its_line(route, monkeypatch):
    async with media_meta_on_fakeredis(monkeypatch):
        media = InboundMediaMetaStore(ConversationsSettings())
        await put_media_meta(media, _HELD_FILES[0], pending=False, bound_record_id="m0", expiry_at=time.time() + 1000)
        files = [MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{_HELD_FILES[0]}")]
        await seed(
            started_message("m0", THREAD_BASE_EPOCH),
            operator_send("o1", THREAD_BASE_EPOCH + 1).model_copy(
                update={"answer_parts": [AnswerPart(message="sent o1", media=files)]}
            ),
            delivered_message("m1", THREAD_BASE_EPOCH + 2),
        )

        opened = await opened_route_turn(turn_opening("m1"))

    assert opened.input.unseen == [ShapedLine(role="assistant", content="sent o1", attachments=[_HELD_FILES[0]])]


@pytest.mark.parametrize("held", [True, False], ids=["held", "gone"])
async def test_an_answer_of_a_file_alone_is_a_line_of_the_session_s_next_turn_while_it_is_held(
    route, monkeypatch, caplog, held
):
    file = _HELD_FILES[0]
    async with media_meta_on_fakeredis(monkeypatch):
        if held:
            media = InboundMediaMetaStore(ConversationsSettings())
            await put_media_meta(media, file, pending=False, bound_record_id="n1", expiry_at=time.time() + 1000)
        part = AnswerPart(media=[MediaItem(kind=MediaKind.IMAGE, url=f"{MEDIA_ROUTE_PREFIX}{file}")])
        await seed(
            started_message("m0", THREAD_BASE_EPOCH),
            send_record("n1", THREAD_BASE_EPOCH + 1).model_copy(update={"answer": "", "answer_parts": [part]}),
            delivered_message("m1", THREAD_BASE_EPOCH + 2),
        )
        with caplog.at_level(logging.WARNING, logger=unseen_module.logger.name):
            first = await opened_route_turn(turn_opening("m1"))
            await first.hand()
            await seed(delivered_message("m2", THREAD_BASE_EPOCH + 3))
            second = await opened_route_turn(turn_opening("m2"))

    assert first.input.unseen == ([ShapedLine(role="assistant", content="", attachments=[file])] if held else [])
    assert second.input.unseen == []
    assert caplog.text.count("the assistant line of record n1 has no text and no file left") == (0 if held else 1)


async def test_a_turn_ending_before_its_kind_writes_nothing_and_a_take_back_writes_once_more(route, monkeypatch):
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        delivered_message("m1", THREAD_BASE_EPOCH + 1),
        delivered_message("m2", THREAD_BASE_EPOCH + 2),
    )
    costs = _Costs(monkeypatch)

    await opened_route_turn(costs.opening("m1"))
    assert costs.counts()[:2] == (0, 0)

    handed = await opened_route_turn(costs.opening("m2"))
    await handed.hand()
    await RouteTurns().take_back("m2")
    assert costs.counts()[:2] == (1, 1)


async def test_the_read_walks_to_the_started_turn_and_without_one_to_its_budget(route, monkeypatch):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 50)
    await seed(
        *(operator_send(f"o{n}", THREAD_BASE_EPOCH + n) for n in range(60)),
        started_message("m0", THREAD_BASE_EPOCH + 60),
    )
    await seed(
        *(operator_send(f"p{n}", THREAD_BASE_EPOCH + 61 + n) for n in range(5)),
        delivered_message("m1", THREAD_BASE_EPOCH + 70),
    )
    costs = _Costs(monkeypatch)
    await opened_route_turn(costs.opening("m1"))
    walked_to_the_turn = costs.walked

    await _store().delete_record(await stored_record("m0"))
    costs.walked = 0
    await opened_route_turn(costs.opening("m1"))

    assert (walked_to_the_turn, costs.walked) == (7, 51)


async def test_the_stamp_after_a_long_backlog_names_each_line_handed(route):
    backlog = 200
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        *(operator_send(f"o{n}", THREAD_BASE_EPOCH + 1 + n) for n in range(backlog)),
    )
    await seed(delivered_message("m1", THREAD_BASE_EPOCH + 1 + backlog))

    assert len(await _handed("m1")) == backlog

    stamp = (await stored_record("m1")).memory_appended
    assert stamp is not None
    assert len(stamp.lines) == backlog


def _injecting_binding() -> StateBinding:
    """A binding injecting its state's note into the input's text and updating it over the turn's value."""
    return state_binding(
        input_injections=[StateInjection(jq=TemplatedText(content=".note"), into="text")], updates=[_LAST]
    )


@pytest.mark.parametrize("bound", [False, True], ids=["no binding", "a binding"])
async def test_a_binding_costs_a_turn_a_state_read_per_injection_and_update_one_state_write_and_no_record_write(
    conversations_env, monkeypatch, target_kind, bound
):
    conversations_env.seed_route("line")
    states = wire_session_route(
        monkeypatch, session_route(target_kind), binding=_injecting_binding() if bound else None
    )
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        operator_send("o1", THREAD_BASE_EPOCH + 1),
        delivered_message("m1", THREAD_BASE_EPOCH + 2),
    )
    costs = _Costs(monkeypatch)

    opened = await opened_route_turn(costs.opening("m1"))
    await opened.hand()
    if bound:
        await bound_input(opened).apply_updates(fake_app(states), "the answer", input_id="in-1", answers_reply=True)

    assert costs.counts() == (1, 0, 3, 0, 1, 0)
    assert (len(states.read_calls), len(states.enqueue_batch_calls)) == ((2, 1) if bound else (0, 0))
    assert (opened.shaped is not None, opened.binding is not None) == (bound, bound)


async def test_the_shaped_input_after_a_long_backlog_holds_each_line_once(conversations_env, monkeypatch, target_kind):
    conversations_env.seed_route("line")
    wire_session_route(monkeypatch, session_route(target_kind), binding=_injecting_binding())
    backlog = 200
    await seed(
        started_message("m0", THREAD_BASE_EPOCH),
        *(operator_send(f"o{n}", THREAD_BASE_EPOCH + 1 + n) for n in range(backlog)),
    )
    await seed(delivered_message("m1", THREAD_BASE_EPOCH + 1 + backlog))

    opened = await opened_route_turn(turn_opening("m1"))

    assert opened.shaped is not None
    assert said(opened.shaped.unseen) == [("assistant", f"sent o{n}") for n in range(backlog)]


# -- a message admitted before its participant's person was merged ---------------------------------


async def test_a_turn_on_a_merged_person_s_message_opens_on_its_thread_for_the_surviving_person(
    conversations_env, monkeypatch, target_kind
):
    conversations_env.seed_route("line")
    start_expr = '{text: "\\(.message) for \\(.turn.subject.person) after \\([.turn.unseen.entries[].id] | join(","))"}'
    route = session_route(target_kind).model_copy(update={"start_expr": TemplatedText(content=start_expr)})
    target = PairingTarget(target_kind=route.target_kind, target_name=route.target_name)
    wire_session_route(monkeypatch, route, multichannel=True)
    seed_linked_person(conversations_env, target, "p-new", "+15550002222", "+15550008888")
    seed_linked_person(conversations_env, target, "p-old", "+15550009999", age_days=1)
    thread = person_thread_id("p-new")
    await seed(
        operator_send("o1", THREAD_BASE_EPOCH, thread=thread),
        delivered_message("m1", THREAD_BASE_EPOCH + 1, thread=thread).model_copy(
            update={"client_address": "+15550002222"}
        ),
    )
    await person_store().merge("p-new", "p-old")

    opened = await opened_route_turn(turn_opening("m1", "hi"))

    assert opened.input.text == "hi for p-old after o1"
