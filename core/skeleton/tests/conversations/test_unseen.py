"""``turn.unseen``: the thread's records the target has not seen, read at the start of every turn.

The unseen of a thread is its records newer than the target's newest completed turn, oldest first,
without the turn's own batch, projected as the participant saw them. The cases below cover one
classification rule each, the bounded walk, the person thread, the block's shape and the memory
mapping, then the turn chokepoint: a turn after a failed turn reads that turn's line, a failed read
is a client-safe error outcome, and a memory-holding agent is caught up once before its run.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from pydantic import BaseModel
from tai42_contract.conversations import (
    ChannelConversationRoute,
    ConversationRoute,
    Person,
    PersonAddress,
    TargetConversationConfig,
)
from tai42_contract.interactions import (
    ParkableRunFailedError,
    ParkedEntry,
    ParkedEntryGoneError,
    VisitAct,
    VisitOutcome,
)
from tai42_contract.template import TemplatedText
from tests.agent._memoryless import MemorylessTestAgent

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import (
    ConversationRecord,
    DeliveryStatus,
    MemoryAppended,
    MemoryRole,
    TurnTarget,
)
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn import accessors as accessors_module
from tai42_skeleton.conversations.turn import agent_turn as agent_turn_module
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import tool_turn as tool_turn_module
from tai42_skeleton.conversations.turn import unseen as unseen_module

from .conftest import (
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    create_record,
    rendered_user_message,
    standing_person,
)

THREAD = "bridge:line:+15550002222"
T = 1_700_000_000.0
# The target the ``line`` route binds, and another target a route may move to.
ECHO: TurnTarget = ("agent", "echo")
PRIOR: TurnTarget = ("agent", "prior")
# A batch key newer than every seeded record: no record is a queued follower.
_NO_FOLLOWERS = (T + 10_000, "")


def _agent_route(route_name: str = "line", *, target_name: str = "echo") -> ConversationRoute:
    return ChannelConversationRoute(
        route_name=route_name,
        door="channel",
        target_kind="agent",
        target_name=target_name,
        execution_key="svc",
        channel="twilio",
        our_identity="+15550001111",
        execution_key_fingerprint="fp-1",
    )


_OUTCOMES: dict[str, dict[str, object]] = {
    "answered": {"answer_status": "answered", "delivery_status": DeliveryStatus.PENDING_DELIVERY},
    "error": {"answer_status": "error", "delivery_status": DeliveryStatus.PENDING_DELIVERY, "error": "internal detail"},
    "silent": {"answer_status": None, "delivery_status": DeliveryStatus.SILENT},
    "pending": {"answer_status": None, "delivery_status": DeliveryStatus.ACCEPTED},
    "merged": {"answer_status": None, "delivery_status": DeliveryStatus.MERGED},
    "superseded": {"answer_status": None, "delivery_status": DeliveryStatus.SUPERSEDED},
}


def _client(
    message_id: str,
    at: float,
    *,
    status: str = "answered",
    target_action: str | None = "started",
    route_name: str = "line",
    thread_id: str = THREAD,
    **over: object,
) -> ConversationRecord:
    """A participant's record at ``at`` with the outcome ``status`` names."""
    fields: dict[str, object] = {
        "message_id": message_id,
        "route_name": route_name,
        "door": "channel",
        "thread_id": thread_id,
        "client_address": "+15550002222",
        "channel": "twilio",
        "our_identity": "+15550001111",
        "provider_message_id": f"P-{message_id}",
        "origin": "client",
        "inbound_text": f"text {message_id}",
        "target_action": target_action,
        "created_at": at,
        "updated_at": at,
        **_OUTCOMES[status],
    }
    if status in ("answered", "error"):
        fields["answer"] = f"answer {message_id}"
    if target_action is not None:
        # A record a turn ran for belongs to the route's target.
        fields["target_kind"], fields["target_name"] = ECHO
    fields.update(over)
    return ConversationRecord(**fields)  # type: ignore[arg-type]


def _operator(
    message_id: str,
    at: float,
    *,
    send: bool = True,
    status: str = "answered",
    target: TurnTarget = ECHO,
    **over: object,
) -> ConversationRecord:
    """An operator record: a hand send, or (``send=False``) a parked turn's late completion of ``target``."""
    target_fields = {} if send else {"target_kind": target[0], "target_name": target[1]}
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel",
        thread_id=THREAD,
        client_address="+15550002222",
        channel="twilio",
        our_identity="+15550001111",
        origin="operator",
        operator_send=send,
        caller_principal="operator-1",
        inbound_text="",
        answer_status=status,  # type: ignore[arg-type]
        answer=f"line {message_id}",
        error="internal detail" if status == "error" else None,
        delivery_status=DeliveryStatus.PENDING_DELIVERY,
        created_at=at,
        updated_at=at,
        **target_fields,  # type: ignore[arg-type]
        **over,  # type: ignore[arg-type]
    )


def _stamp(lines: dict[str, list[MemoryRole]], target: TurnTarget = ECHO) -> MemoryAppended:
    """The memory stamp of a catch-up that appended ``lines`` to ``target``'s thread memory."""
    return MemoryAppended(target_kind=target[0], target_name=target[1], lines=lines)


def _send(message_id: str, at: float, *, turn: str | None = None) -> ConversationRecord:
    """A send record, made inside the turn ``turn`` names or (``None``) outside any turn."""
    return ConversationRecord(
        message_id=message_id,
        route_name="line",
        door="channel",
        thread_id=THREAD,
        client_address="+15550002222",
        channel="twilio",
        our_identity="+15550001111",
        origin="send",
        sent_by="notify",
        turn_message_id=turn,
        inbound_text="",
        answer_status="answered",
        answer=f"sent {message_id}",
        delivery_status=DeliveryStatus.DELIVERED,
        created_at=at,
        updated_at=at,
    )


@pytest.fixture
def thread(env, monkeypatch):
    """The real record store on the faked redis, behind a manager serving one agent route."""
    env.seed_route("line")
    env.seed_route("other")
    manager = FakeManager(_agent_route(), _agent_route("other"))
    _wire(monkeypatch, manager)
    return manager


async def _seed(*records: ConversationRecord) -> None:
    store = _store()
    for record in records:
        # An intake record is created holding its intake lease, as the door creates it.
        lease = "intake-1" if record.delivery_status is DeliveryStatus.ACCEPTED else None
        await create_record(store, record, intake_token=lease)
        if record.memory_appended is not None:
            await store.mark_memory_appended(record.message_id, record.memory_appended)


async def _read(
    *,
    skip: tuple[str, ...] = (),
    after: tuple[float, str] = _NO_FOLLOWERS,
    thread_id: str = THREAD,
    target: TurnTarget = ECHO,
) -> unseen_module.ThreadUnseen:
    return await unseen_module.read_unseen(
        "line",
        thread_id,
        target=target,
        skip=frozenset(skip),
        after=after,  # type: ignore[arg-type]
    )


def _ids(unseen: unseen_module.ThreadUnseen) -> list[str]:
    return [record.message_id for record in unseen.records]


def _memory(unseen: unseen_module.ThreadUnseen) -> list[dict[str, str]]:
    """The thread messages a memory-holding agent is owed from ``unseen``, in append order."""
    return [line.message for line in unseen.memory_lines()]


def _entries(unseen: unseen_module.ThreadUnseen) -> list[dict[str, Any]]:
    """The ``entries`` list of ``unseen``'s block."""
    return cast("list[dict[str, Any]]", unseen.block()["entries"])


# -- the classification, one rule per case -------------------------------------------------


@pytest.mark.parametrize("stop_status", ["answered", "silent"])
async def test_the_target_completed_turn_is_the_stop(thread, stop_status):
    await _seed(
        _client("c0", T, status="error"),
        _client("c1", T + 1, status=stop_status),
        _client("c2", T + 2, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c2"]
    assert unseen.truncated is False


async def test_the_turn_own_batch_is_skipped(thread):
    await _seed(
        _client("c1", T + 1),
        _client("c2", T + 2, status="error"),
        _client("s1", T + 3, status="superseded", target_action=None, successor_id="c4"),
        _client("c4", T + 4, status="pending", target_action=None),
    )
    unseen = await _read(skip=("s1", "c4"), after=(T + 4, "c4"))
    assert _ids(unseen) == ["c2"]


async def test_a_late_completion_is_its_target_own_output_and_the_parked_turn_is_the_stop(thread):
    # ``p`` parked; while its run was parked an operator sent ``o`` and a turn ``e`` failed; the run
    # then resumed and its late reply ``late`` was delivered.
    await _seed(
        _client("c0", T, status="error"),
        _client("p", T + 1, status="silent", unseen_pending=[]),
        _operator("o", T + 2),
        _client("e", T + 3, status="error"),
        _operator("late", T + 4, send=False),
    )
    unseen = await _read()
    assert _ids(unseen) == ["o", "e"]
    assert [(line.record_id, line.role) for line in unseen.memory_lines()] == [("o", "assistant"), ("e", "assistant")]
    assert _ids(await _read(target=PRIOR)) == ["c0", "p", "o", "e", "late"]


async def test_a_failed_late_completion_is_unseen(thread):
    await _seed(
        _client("c1", T + 1, status="silent"),
        _operator("late", T + 2, send=False, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["late"]
    [entry] = _entries(unseen)
    assert entry["outcome"] == {"status": "error", "answer": "line late", "parts": None}


@pytest.mark.parametrize(
    ("status", "target_action"),
    [("silent", "none"), ("answered", "none"), ("error", None), ("error", "started"), ("answered", "taken")],
    ids=["manual-turn", "turn-without-target", "stranded-redrive", "failed-turn", "taken-outcome"],
)
async def test_a_turn_the_target_did_not_complete_is_unseen(thread, status, target_action):
    await _seed(_client("c0", T), _client("c1", T + 1, status=status, target_action=target_action))
    assert _ids(await _read()) == ["c1"]


async def test_two_consecutive_failed_turns_are_both_unseen_oldest_first(thread):
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="error"),
        _client("c2", T + 2, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c1", "c2"]
    assert [entry["id"] for entry in _entries(unseen)] == ["c1", "c2"]


async def test_a_stranded_intake_older_than_the_lead_is_reported_pending(thread):
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="pending", target_action=None),
        _client("c2", T + 2, status="pending", target_action=None),
    )
    unseen = await _read(skip=("c2",), after=(T + 2, "c2"))
    assert _ids(unseen) == ["c1"]
    [entry] = _entries(unseen)
    assert entry["target_action"] is None
    assert entry["outcome"] == {"status": None, "answer": None, "parts": None}


async def test_a_queued_follower_is_never_unseen(thread):
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="error"),
        _client("lead", T + 2, status="pending", target_action=None),
        _client("next", T + 3, status="pending", target_action=None),
    )
    unseen = await _read(skip=("lead",), after=(T + 2, "lead"))
    assert _ids(unseen) == ["c1"]
    assert all("text next" not in message["content"] for message in _memory(unseen))


async def test_an_operator_send_is_unseen(thread):
    await _seed(_client("c0", T), _operator("op1", T + 1))
    assert _ids(await _read()) == ["op1"]


async def test_a_send_outside_any_turn_is_unseen(thread):
    await _seed(_client("c0", T), _send("s1", T + 1))
    assert _ids(await _read()) == ["s1"]


async def test_a_send_inside_a_failed_turn_is_surfaced_with_it(thread):
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="error"),
        _send("s1", T + 1.5, turn="c1"),
    )
    assert _ids(await _read()) == ["c1", "s1"]


async def test_a_send_inside_a_completed_turn_is_not_surfaced(thread):
    await _seed(
        _client("c0", T, status="error"),
        _client("c1", T + 1),
        _send("s1", T + 1.5, turn="c1"),
        _client("c2", T + 2, status="error"),
    )
    assert _ids(await _read()) == ["c2"]


@pytest.mark.parametrize(
    ("successor_status", "expected"),
    [("error", ["m1", "c2"]), ("answered", [])],
    ids=["successor-unseen", "successor-completed"],
)
async def test_a_merged_record_rides_with_its_successor(thread, successor_status, expected):
    await _seed(
        _client("c0", T),
        _client("m1", T + 1, status="merged", target_action=None, successor_id="c2"),
        _client("c2", T + 2, status=successor_status),
    )
    assert _ids(await _read()) == expected


async def test_the_first_turn_after_a_greeting_only_turn_reads_it(thread):
    # The thread's only record is a turn answered by a platform line with no target run.
    await _seed(_client("c1", T + 1, target_action="none"))
    unseen = await _read()
    assert _ids(unseen) == ["c1"]
    assert _memory(unseen) == [
        {"role": "user", "content": "text c1"},
        {"role": "assistant", "content": "answer c1"},
    ]


async def test_a_person_thread_reads_every_route_the_person_spans(thread, env):
    person = standing_person("15550002222", "line", "other")
    env.seed_person(person)
    person_thread = person_thread_id(person.person_id)
    await _seed(
        _client("r1", T + 1, thread_id=person_thread),
        _client("r2", T + 2, route_name="other", thread_id=person_thread, status="error"),
        _client("r3", T + 3, thread_id=person_thread, status="silent", target_action="none"),
    )
    assert _ids(await _read(thread_id=person_thread)) == ["r2", "r3"]


async def test_a_walk_past_the_budget_is_truncated_and_warned(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)
    await _seed(*(_client(f"c{n}", T + n, status="error") for n in range(5)))
    with caplog.at_level(logging.WARNING):
        unseen = await _read()
    assert unseen.truncated is True
    assert _ids(unseen) == ["c2", "c3", "c4"]
    assert unseen.block()["truncated"] is True
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("line" in message and THREAD in message for message in warnings)


async def test_a_reread_past_the_budget_warns_with_the_unseen_records_handed(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)
    await _seed(
        *(_client(f"a{n}", T + n, status="pending", target_action=None) for n in range(1, 4)),
        _client("s", T + 4, unseen_pending=["a1", "a2", "a3"]),
        _client("x", T + 5, status="error"),
    )
    with caplog.at_level(logging.WARNING):
        unseen = await _read()
    assert unseen.truncated is True
    assert _ids(unseen) == ["a3", "x"]
    [warning] = [r.getMessage() for r in caplog.records if r.name == unseen_module.logger.name]
    # Three records were read (the stop, ``x`` and the re-read ``a3``); two of them are unseen.
    assert "the turn is handed the 2 unseen records found within it" in warning


# -- the projection -----------------------------------------------------------------------


async def test_an_entry_is_what_the_participant_saw_and_never_the_error_detail(thread):
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="error"),
        _operator("op2", T + 2),
        _client(
            "e3",
            T + 3,
            status="error",
            inbound_kind="event",
            inbound_text="",
            inbound_event={"event_id": "E3", "kind": "provider.update", "payload": {"n": 1}},
        ),
    )
    block = (await _read()).block()
    assert block == {
        "truncated": False,
        "entries": [
            {
                "id": "c1",
                "origin": "client",
                "target_action": "started",
                "target_kind": "agent",
                "target_name": "echo",
                "inbound": {"id": "P-c1", "kind": "message", "source": "twilio", "text": "text c1"},
                "outcome": {"status": "error", "answer": "answer c1", "parts": None},
            },
            {
                "id": "op2",
                "origin": "operator",
                "target_action": None,
                "target_kind": None,
                "target_name": None,
                "inbound": None,
                "outcome": {"status": "answered", "answer": "line op2", "parts": None},
            },
            {
                "id": "e3",
                "origin": "client",
                "target_action": "started",
                "target_kind": "agent",
                "target_name": "echo",
                "inbound": {
                    "id": "E3",
                    "kind": "event",
                    "source": "event:provider.update",
                    "text": None,
                    "event": {"id": "E3", "kind": "provider.update", "payload": {"n": 1}},
                },
                "outcome": {"status": "error", "answer": "answer e3", "parts": None},
            },
        ],
    }
    assert "internal detail" not in json.dumps(block)


async def test_memory_lines_add_what_the_agent_neither_produced_nor_received(thread):
    await _seed(
        _client("c0", T),
        _client("m1", T + 1, status="silent", target_action="none"),
        _operator("op2", T + 2),
        _client("c3", T + 3, status="error"),
    )
    assert _memory(await _read()) == [
        {"role": "user", "content": "text m1"},
        {"role": "assistant", "content": "line op2"},
        {"role": "assistant", "content": "answer c3"},
    ]


# -- the turn chokepoint ------------------------------------------------------------------


async def _accept(text: str, provider_message_id: str, *, our_identity: str = "+15550001111") -> str:
    return await turn_module.accept(
        "twilio",
        our_identity,
        "+15550002222",
        "+15550002222",
        text,
        provider_message_id,
        medium_message_id=None,
        reply_to_medium_message_id=None,
    )


async def test_a_turn_after_a_failed_turn_receives_the_failed_line(env, monkeypatch):
    env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    calls = {"n": 0}

    def _tool(kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("tool down")
        return "ok"

    tools = _wire_tool(monkeypatch, _tool)

    failed_id = await _accept("first", "PID1")
    await _settle()
    await _accept("second", "PID2")
    await _settle()

    assert tools.calls[0]["arguments"]["turn"]["unseen"] == {"truncated": False, "entries": []}
    failed = await _store().get_record(failed_id)
    assert failed is not None
    assert failed.answer_status == "error"
    assert failed.target_action == "started"
    assert tools.calls[1]["arguments"]["turn"]["unseen"] == {
        "truncated": False,
        "entries": [
            {
                "id": failed_id,
                "origin": "client",
                "target_action": "started",
                "target_kind": "tool",
                "target_name": "echo-tool",
                "inbound": {"id": "PID1", "kind": "message", "source": "twilio", "text": "first"},
                "outcome": {"status": "error", "answer": failed.answer, "parts": None},
            }
        ],
    }


async def test_an_unseen_read_that_fails_is_a_client_safe_error(env, monkeypatch):
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    tools = _wire_tool(monkeypatch, lambda kwargs: "ok")

    def _unreachable(self, route_names, thread_id):
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(ConversationRecordStore, "iter_thread_records", _unreachable)

    message_id = await _accept("hi", "PID1")
    await _settle()

    assert tools.calls == []
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.target_action == "none"
    assert record.error is not None
    assert "store unreachable" not in record.error


class _EchoInput(BaseModel):
    user_message: TemplatedText | None = None


class _CatchUpAgent(MemorylessTestAgent):
    """A memory-holding agent whose first run fails; it logs runs and appends in call order."""

    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self, *, append_fails: bool = False) -> None:
        self.events: list[tuple[str, object]] = []
        self._append_fails = append_fails

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.events.append(("run", text))
        if len(self.events) == 1:
            raise RuntimeError("model down")
        return f"echo: {text}"

    async def append_thread_messages(self, *, thread_id: str, messages, **kwargs) -> None:
        if self._append_fails:
            raise RuntimeError("checkpoint write refused")
        self.events.append(("append", (thread_id, messages)))


async def test_a_memory_agent_is_caught_up_once_before_its_run(env, monkeypatch):
    agent = _CatchUpAgent()
    env.seed_route("line")
    _wire(monkeypatch, FakeManager(_agent_route()), FakeChannel())
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": agent})

    failed_id = await _accept("first", "PID1")
    await _settle()
    answered_id = await _accept("second", "PID2")
    await _settle()

    failed = await _store().get_record(failed_id)
    assert failed is not None
    assert failed.answer_status == "error"
    # The failed turn's target received "first" as its input; only the line it never produced is appended.
    assert agent.events == [
        ("run", "first"),
        ("append", (THREAD, [{"role": "assistant", "content": failed.answer}])),
        ("run", "second"),
    ]
    answered = await _store().get_record(answered_id)
    assert answered is not None
    assert answered.answer_status == "answered"
    assert answered.target_action == "started"


async def test_a_memory_append_that_fails_is_a_client_safe_error(env, monkeypatch):
    agent = _CatchUpAgent(append_fails=True)
    env.seed_route("line")
    _wire(monkeypatch, FakeManager(_agent_route()), FakeChannel())
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {"echo": agent})

    await _accept("first", "PID1")
    await _settle()
    message_id = await _accept("second", "PID2")
    await _settle()

    assert agent.events == [("run", "first")]
    record = await _store().get_record(message_id)
    assert record is not None
    assert record.answer_status == "error"
    assert record.target_action == "none"


async def test_a_failed_turn_is_appended_to_memory_once_across_the_next_turns(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c1", T + 1), _client("c2", T + 2, status="silent", target_action="none"))
    agent = _ScriptedAgent(RuntimeError("model down"), RuntimeError("model down"))
    _wire_agent(monkeypatch, agent)

    third = await _turn("third", "PID3")
    fourth = await _turn("fourth", "PID4")
    await _turn("fifth", "PID5")

    assert third.memory_appended == _stamp({"c2": ["user"]})
    assert fourth.memory_appended == _stamp({third.message_id: ["assistant"]})
    assert agent.events == [
        ("append", (THREAD, [{"role": "user", "content": "text c2"}])),
        ("run", "third"),
        ("append", (THREAD, [{"role": "assistant", "content": third.answer}])),
        ("run", "fourth"),
        ("append", (THREAD, [{"role": "assistant", "content": fourth.answer}])),
        ("run", "fifth"),
    ]


async def test_a_stamped_turn_refused_after_its_catch_up_owes_both_its_lines_and_nothing_older(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c1", T + 1), _client("c2", T + 2, status="silent", target_action="none"))
    agent = _ScriptedAgent()
    _wire_agent(monkeypatch, agent)
    real_contract = agent_turn_module.evaluate_door_contract
    refusals = iter([True])

    async def _contract(route, payload, parked):
        if next(refusals, False):
            raise ValueError("contract refused")
        return await real_contract(route, payload, parked)

    monkeypatch.setattr(agent_turn_module, "evaluate_door_contract", _contract)

    third = await _turn("third", "PID3")
    await _turn("fourth", "PID4")

    assert third.answer_status == "error"
    assert third.target_action == "none"
    assert third.memory_appended == _stamp({"c2": ["user"]})
    assert agent.events == [
        ("append", (THREAD, [{"role": "user", "content": "text c2"}])),
        (
            "append",
            (THREAD, [{"role": "user", "content": "third"}, {"role": "assistant", "content": third.answer}]),
        ),
        ("run", "fourth"),
    ]


async def test_a_memory_agent_owed_nothing_writes_no_stamp_and_the_next_owed_set_is_unchanged(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c0", T))
    agent = _ScriptedAgent(RuntimeError("model down"))
    _wire_agent(monkeypatch, agent)

    first = await _turn("first", "PID1")
    second = await _turn("second", "PID2")

    assert first.memory_appended is None
    assert second.memory_appended == _stamp({first.message_id: ["assistant"]})
    assert agent.events == [
        ("run", "first"),
        ("append", (THREAD, [{"role": "assistant", "content": first.answer}])),
        ("run", "second"),
    ]


async def test_a_memory_stamp_that_fails_is_a_client_safe_error(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c1", T + 1), _client("c2", T + 2, status="silent", target_action="none"))
    agent = _ScriptedAgent()
    _wire_agent(monkeypatch, agent)

    async def _refused(self, message_id, lines):
        raise ConnectionError("store unreachable")

    monkeypatch.setattr(ConversationRecordStore, "mark_memory_appended", _refused)

    record = await _turn("third", "PID3")

    assert agent.events == [("append", (THREAD, [{"role": "user", "content": "text c2"}]))]
    assert record.answer_status == "error"
    assert record.target_action == "none"
    assert record.memory_appended is None
    assert record.error is not None
    assert "store unreachable" not in record.error


# -- what the visit did with the target ----------------------------------------------------


class _ScriptedAgent(MemorylessTestAgent):
    """A memory-holding agent whose runs answer or raise in the order given, then echo."""

    tool_name = "echo"
    ToolInput = _EchoInput

    def __init__(self, *runs: str | Exception) -> None:
        self.events: list[tuple[str, object]] = []
        self._runs = list(runs)

    async def run(self, *, user_message: TemplatedText | None = None, thread_id: str | None = None, **kwargs):
        text = rendered_user_message(user_message)
        self.events.append(("run", text))
        result = self._runs.pop(0) if self._runs else f"echo: {text}"
        if isinstance(result, Exception):
            raise result
        return result

    async def append_thread_messages(self, *, thread_id: str, messages, **kwargs) -> None:
        self.events.append(("append", (thread_id, messages)))


def _wire_agent(monkeypatch, *agents: _ScriptedAgent, routes: tuple[ConversationRoute, ...] | None = None) -> None:
    _wire(monkeypatch, FakeManager(*(routes or (_agent_route(),))), FakeChannel())
    monkeypatch.setattr(accessors_module, "_agent_registry", lambda: {agent.tool_name: agent for agent in agents})


async def _turn(text: str, provider_message_id: str, *, our_identity: str = "+15550001111") -> ConversationRecord:
    message_id = await _accept(text, provider_message_id, our_identity=our_identity)
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


def _visiting(monkeypatch, module: Any, *acts: VisitAct, ends: VisitOutcome | BaseException) -> None:
    """Replace ``module``'s visit with one that tells ``on_act`` of ``acts`` in order, then ends as ``ends``."""

    async def _visit(*, on_act=None, **kwargs):
        for act in acts:
            if on_act is not None:
                await on_act(act)
        if isinstance(ends, BaseException):
            raise ends
        return ends

    monkeypatch.setattr(module, "visit", _visit)


def _act(action: str, phase: str = "committed") -> VisitAct:
    return VisitAct(action=action, interaction_ids=() if action == "start" else ("i-1",), phase=phase)  # type: ignore[arg-type]


@pytest.fixture(params=["not-registered", "pending-caller-ask", "door-contract"])
def refused_agent(request, env, monkeypatch) -> _ScriptedAgent:
    agent = _ScriptedAgent()
    env.seed_route("line")
    if request.param == "not-registered":
        _wire(monkeypatch, FakeManager(_agent_route()), FakeChannel())
        monkeypatch.setattr(accessors_module, "_agent_registry", dict)
        return agent
    _wire_agent(monkeypatch, agent)
    if request.param == "pending-caller-ask":

        async def _parked():
            return [ParkedEntry(id="i-1", status="asking", to="caller")]

        monkeypatch.setattr(agent_turn_module, "list_parked", _parked)
    else:

        async def _contract(route, payload, parked):
            raise ValueError("contract refused")

        monkeypatch.setattr(agent_turn_module, "evaluate_door_contract", _contract)
    return agent


async def test_a_refused_agent_turn_records_none_and_owes_its_user_line(refused_agent):
    record = await _turn("first", "PID1")
    assert record.answer_status == "error"
    assert record.target_action == "none"
    assert refused_agent.events == []
    unseen = await _read()
    assert _ids(unseen) == [record.message_id]
    assert _memory(unseen) == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": record.answer},
    ]


async def test_a_cancel_only_visit_records_none_and_is_unseen(env, monkeypatch):
    env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda kwargs: "unused")
    _visiting(
        monkeypatch,
        tool_turn_module,
        _act("cancel", "before"),
        ends=VisitOutcome(action="none", cancelled=["i-1"], kind="none"),
    )

    record = await _turn("stop that", "PID1")

    assert record.delivery_status is DeliveryStatus.SILENT
    assert record.target_action == "none"
    unseen = await unseen_module.read_unseen(
        "tool-line", record.thread_id, target=("tool", "echo-tool"), skip=frozenset(), after=_NO_FOLLOWERS
    )
    assert _ids(unseen) == [record.message_id]


async def test_a_taken_finished_outcome_owes_its_user_line_and_not_its_answer(env, monkeypatch):
    env.seed_route("line")
    _wire_agent(monkeypatch, _ScriptedAgent())
    _visiting(
        monkeypatch,
        agent_turn_module,
        _act("take", "before"),
        _act("take"),
        ends=VisitOutcome(action="taken", kind="result", result="settled answer"),
    )

    record = await _turn("first", "PID1")

    assert record.answer_status == "answered"
    assert record.answer == "settled answer"
    assert record.target_action == "taken"
    unseen = await _read()
    assert _ids(unseen) == [record.message_id]
    assert _memory(unseen) == [{"role": "user", "content": "first"}]


async def test_a_taken_failed_outcome_owes_its_error_line(env, monkeypatch):
    env.seed_route("line")
    _wire_agent(monkeypatch, _ScriptedAgent())
    _visiting(
        monkeypatch,
        agent_turn_module,
        _act("take", "before"),
        _act("take"),
        ends=ParkableRunFailedError({"message": "the run failed while it waited"}),
    )

    record = await _turn("first", "PID1")

    assert record.answer_status == "error"
    assert record.target_action == "taken"
    assert _memory(await _read()) == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": record.answer},
    ]


async def test_a_resumed_answered_turn_is_the_stop(env, monkeypatch):
    env.seed_route("line")
    _wire_agent(monkeypatch, _ScriptedAgent())
    _visiting(
        monkeypatch,
        agent_turn_module,
        _act("resume", "before"),
        _act("resume"),
        ends=VisitOutcome(action="resumed", kind="result", result="resumed answer"),
    )

    record = await _turn("yes", "PID1")

    assert record.answer_status == "answered"
    assert record.target_action == "resumed"
    assert _ids(await _read()) == []


async def test_a_resume_claim_that_never_committed_records_none(env, monkeypatch):
    env.seed_route("line")
    _wire_agent(monkeypatch, _ScriptedAgent())
    _visiting(
        monkeypatch, agent_turn_module, _act("resume", "before"), ends=ParkedEntryGoneError("claim lost its race")
    )

    record = await _turn("yes", "PID1")

    assert record.answer_status == "error"
    assert record.target_action == "none"


async def test_a_started_tool_turn_records_started(env, monkeypatch):
    env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda kwargs: "ok")

    record = await _turn("hi", "PID1")

    assert record.answer_status == "answered"
    assert record.target_action == "started"


# -- what the target's memory already holds -------------------------------------------------


@pytest.mark.parametrize(
    ("stamp_target", "expected_memory"),
    [(ECHO, []), (PRIOR, [{"role": "user", "content": "text c2"}])],
    ids=["this-target-stamp", "another-target-stamp"],
)
async def test_a_lead_superseded_into_this_turn_hands_what_its_catch_up_appended(thread, stamp_target, expected_memory):
    await _seed(
        _client("c1", T + 1),
        _client("c2", T + 2, status="silent", target_action="none"),
        _client(
            "s3",
            T + 3,
            status="superseded",
            target_action=None,
            successor_id="c4",
            memory_appended=_stamp({"c2": ["user"]}, stamp_target),
        ),
        _client("c4", T + 4, status="pending", target_action=None),
    )
    unseen = await _read(skip=("s3", "c4"), after=(T + 4, "c4"))
    assert _ids(unseen) == ["c2"]
    assert _memory(unseen) == expected_memory


async def test_a_record_a_later_catch_up_appended_owes_only_its_other_lines(thread):
    await _seed(
        _client("c1", T + 1),
        _client("c2", T + 2, status="silent", target_action="none"),
        _client("s3", T + 3, status="superseded", target_action=None, successor_id="c5"),
        _client("c4", T + 4, status="error", target_action="none", memory_appended=_stamp({"c2": ["user"]})),
        _client("c5", T + 5, status="error", target_action="none"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c2", "s3", "c4", "c5"]
    assert _memory(unseen) == [
        {"role": "user", "content": "text s3"},
        {"role": "user", "content": "text c4"},
        {"role": "assistant", "content": "answer c4"},
        {"role": "user", "content": "text c5"},
        {"role": "assistant", "content": "answer c5"},
    ]


@pytest.mark.parametrize("successor_target", [ECHO, PRIOR], ids=["successor-of-this-target", "successor-of-another"])
@pytest.mark.parametrize(
    ("successor_status", "successor_lines"),
    [
        ("silent", [{"role": "user", "content": "text m4"}]),
        ("error", [{"role": "user", "content": "text m4"}, {"role": "assistant", "content": "answer m4"}]),
    ],
    ids=["manual-successor", "unseen-read-failed-successor"],
)
async def test_a_rider_hands_what_its_catch_up_appended(thread, successor_status, successor_lines, successor_target):
    await _seed(
        _client("c1", T + 1),
        _client("c2", T + 2, status="silent", target_action="none"),
        _client(
            "s3",
            T + 3,
            status="superseded",
            target_action=None,
            successor_id="m4",
            memory_appended=_stamp({"c2": ["user"]}),
        ),
        _client(
            "m4",
            T + 4,
            status=successor_status,
            target_action="none",
            target_kind=successor_target[0],
            target_name=successor_target[1],
        ),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c2", "s3", "m4"]
    assert _memory(unseen) == [{"role": "user", "content": "text s3"}, *successor_lines]


async def test_a_redriven_turn_hands_what_its_catch_up_appended_to_its_stamp_target_only(thread):
    # ``c1``'s catch-up appended c0's lines to the echo agent's memory; its worker then died and
    # the re-drive failed it in place with no target.
    await _seed(
        _client("s", T),
        _client("c0", T + 1, status="error", target_action="none"),
        _client("c1", T + 2, status="error", target_action=None, memory_appended=_stamp({"c0": ["user", "assistant"]})),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c0", "c1"]
    assert _memory(unseen) == [
        {"role": "user", "content": "text c1"},
        {"role": "assistant", "content": "answer c1"},
    ]
    other = await _read(target=PRIOR)
    assert _ids(other) == ["s", "c0", "c1"]
    assert [(line.record_id, line.role) for line in other.memory_lines()] == [
        ("s", "user"),
        ("s", "assistant"),
        ("c0", "user"),
        ("c0", "assistant"),
        ("c1", "user"),
        ("c1", "assistant"),
    ]


# -- below the stop: what the stop's own read left pending ----------------------------------


async def test_a_message_failed_in_place_after_the_stop_reaches_the_next_turn(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c0", T), _client("c1", T + 1, status="pending", target_action=None))
    agent = _ScriptedAgent()
    _wire_agent(monkeypatch, agent)

    first = await _turn("first", "PID1")
    stranded = await _store().get_record("c1")
    assert stranded is not None
    await redrive_module._fail_stranded_turn(_store(), stranded)
    failed = await _store().get_record("c1")
    assert failed is not None
    listed = await _read()
    second = await _turn("second", "PID2")

    assert first.answer_status == "answered"
    assert first.unseen_pending == ["c1"]
    assert _ids(listed) == ["c1"]
    [entry] = _entries(listed)
    assert entry["target_action"] is None
    assert entry["outcome"] == {"status": "error", "answer": failed.answer, "parts": None}
    # The participant line went to memory with the first turn; the failure line goes once, now.
    assert agent.events == [
        ("append", (THREAD, [{"role": "user", "content": "text c1"}])),
        ("run", "first"),
        ("append", (THREAD, [{"role": "assistant", "content": failed.answer}])),
        ("run", "second"),
    ]
    assert second.memory_appended == _stamp({"c1": ["assistant"]})
    assert second.unseen_pending == []


async def test_a_message_still_pending_is_listed_at_every_turn_until_it_settles(env, monkeypatch):
    env.seed_route("line")
    await _seed(_client("c0", T), _client("c1", T + 1, status="pending", target_action=None))
    agent = _ScriptedAgent()
    _wire_agent(monkeypatch, agent)

    first = await _turn("first", "PID1")
    second = await _turn("second", "PID2")
    still_pending = await _read()
    stranded = await _store().get_record("c1")
    assert stranded is not None
    await redrive_module._fail_stranded_turn(_store(), stranded)
    failed = await _store().get_record("c1")
    assert failed is not None
    third = await _turn("third", "PID3")

    assert (first.unseen_pending, second.unseen_pending, third.unseen_pending) == (["c1"], ["c1"], [])
    assert _ids(still_pending) == ["c1"]
    assert _entries(still_pending)[0]["outcome"]["status"] is None
    assert agent.events == [
        ("append", (THREAD, [{"role": "user", "content": "text c1"}])),
        ("run", "first"),
        ("run", "second"),
        ("append", (THREAD, [{"role": "assistant", "content": failed.answer}])),
        ("run", "third"),
    ]


@pytest.mark.parametrize(
    ("older_status", "expected_ids", "expected_memory"),
    [
        ("error", ["a"], [{"role": "assistant", "content": "answer a"}]),
        ("answered", [], []),
    ],
    ids=["older-turn-failed", "older-turn-answered"],
)
async def test_an_older_turn_that_completes_after_a_newer_one(thread, older_status, expected_ids, expected_memory):
    # ``b`` won the thread before the older ``a`` and listed it pending; ``a`` then ran and completed.
    await _seed(
        _client("c0", T),
        _client("a", T + 1, status=older_status),
        _client("b", T + 2, unseen_pending=["a"], memory_appended=_stamp({"a": ["user"]})),
    )
    unseen = await _read()
    assert _ids(unseen) == expected_ids
    assert _memory(unseen) == expected_memory


async def test_an_older_failed_turn_is_appended_once_past_the_turn_that_appended_it(thread):
    await _seed(
        _client("c0", T),
        _client("a", T + 1, status="error"),
        _client("b", T + 2, unseen_pending=["a"], memory_appended=_stamp({"a": ["user"]})),
        _client("n", T + 3, status="error", memory_appended=_stamp({"a": ["assistant"]})),
    )
    unseen = await _read()
    assert _ids(unseen) == ["a", "n"]
    assert _memory(unseen) == [{"role": "assistant", "content": "answer n"}]


async def test_a_stamped_turn_below_the_stop_hands_what_it_appended(thread):
    # ``a`` lost the thread to ``b``, then ran, appended c1's failure line, and failed.
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="error", target_action=None),
        _client("a", T + 2, status="error", memory_appended=_stamp({"c1": ["assistant"]})),
        _client("b", T + 3, unseen_pending=["c1", "a"], memory_appended=_stamp({"c1": ["user"], "a": ["user"]})),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c1", "a"]
    assert _memory(unseen) == [{"role": "assistant", "content": "answer a"}]


async def test_a_stamped_failed_turn_that_ran_before_the_stop_is_not_appended_twice(thread):
    # ``f`` won the thread before the older ``s`` and failed; ``s`` then ran, appended f's line, and answered.
    await _seed(
        _client("c0", T),
        _client("c1", T + 1, status="silent", target_action="none"),
        _client("s", T + 2, unseen_pending=[], memory_appended=_stamp({"f": ["assistant"]})),
        _client(
            "f", T + 3, status="error", unseen_pending=["s"], memory_appended=_stamp({"c1": ["user"], "s": ["user"]})
        ),
    )
    unseen = await _read()
    assert _ids(unseen) == ["f"]
    assert _memory(unseen) == []


# -- whose turn it is -------------------------------------------------------------------------


async def test_a_route_moved_to_another_target_hands_it_the_whole_thread(thread):
    await _seed(
        _client("a0", T, target_kind="agent", target_name="prior"),
        _client("a1", T + 1, target_kind="agent", target_name="prior", memory_appended=_stamp({"a0": ["user"]}, PRIOR)),
    )
    unseen = await _read()
    assert _ids(unseen) == ["a0", "a1"]
    # Each entry names the target its turn ran against, so the new target reads it as another's turn.
    entries = cast(list[dict[str, object]], unseen.block()["entries"])
    assert [(entry["target_kind"], entry["target_name"]) for entry in entries] == [("agent", "prior")] * 2
    assert _memory(unseen) == [
        {"role": "user", "content": "text a0"},
        {"role": "assistant", "content": "answer a0"},
        {"role": "user", "content": "text a1"},
        {"role": "assistant", "content": "answer a1"},
    ]


async def test_a_route_moved_back_stops_at_its_target_own_last_turn(thread):
    await _seed(
        _client("a0", T, target_kind="agent", target_name="prior"),
        _client("b1", T + 1),
        _client("b2", T + 2, status="error"),
    )
    assert _ids(await _read(target=PRIOR)) == ["b1", "b2"]
    assert _ids(await _read()) == ["b2"]


class _PriorAgent(_ScriptedAgent):
    tool_name = "prior"


async def test_a_retargeted_route_catches_the_new_target_up_on_the_old_target_turns(env, monkeypatch):
    env.seed_route("line")
    echo, prior = _ScriptedAgent(), _PriorAgent()
    _wire_agent(monkeypatch, echo, prior, routes=(_agent_route(target_name="prior"),))
    first = await _turn("first", "PID1")
    _wire_agent(monkeypatch, echo, prior)
    second = await _turn("second", "PID2")

    assert (first.target_kind, first.target_name, first.target_action) == ("agent", "prior", "started")
    assert (second.target_kind, second.target_name) == ECHO
    assert prior.events == [("run", "first")]
    assert echo.events == [
        ("append", (THREAD, [{"role": "user", "content": "first"}, {"role": "assistant", "content": first.answer}])),
        ("run", "second"),
    ]
    assert second.memory_appended == _stamp({first.message_id: ["user", "assistant"]})


async def test_a_late_completion_is_its_own_target_line_and_another_target_unseen(thread):
    await _seed(
        _client("c0", T, status="error"),
        _operator("done", T + 1, send=False),
        _client("c2", T + 2, status="error"),
    )
    assert _ids(await _read()) == ["c0", "c2"]
    assert _ids(await _read(target=PRIOR)) == ["c0", "done", "c2"]


@pytest.mark.parametrize(
    ("m2_status", "expected_memory", "expected_pending"),
    [("error", [("m2", "assistant")], []), ("pending", [], ["m2"])],
    ids=["failed-in-place", "still-pending"],
)
async def test_what_the_parked_turn_left_pending_is_reread_past_its_late_completion(
    thread, m2_status, expected_memory, expected_pending
):
    await _seed(
        _client("m2", T + 1, status=m2_status, target_action=None),
        _client("p", T + 2, status="silent", unseen_pending=["m2"], memory_appended=_stamp({"m2": ["user"]})),
        _operator("late", T + 3, send=False),
    )
    unseen = await _read()
    assert _ids(unseen) == ["m2"]
    assert [(line.record_id, line.role) for line in unseen.memory_lines()] == expected_memory
    assert unseen.pending_ids == expected_pending


# -- the record fields ----------------------------------------------------------------------


async def test_the_turn_facts_are_on_the_admin_view_only(thread):
    record = _client("c1", T + 1, unseen_pending=["c0"], memory_appended=_stamp({"c0": ["user"]}))
    view = record.view()
    assert (view["target_action"], view["target_kind"], view["target_name"]) == ("started", "agent", "echo")
    assert view["unseen_pending"] == ["c0"]
    assert view["memory_appended"] == {"target_kind": "agent", "target_name": "echo", "lines": {"c0": ["user"]}}
    caller = record.caller_view()
    for name in ("target_action", "target_kind", "target_name", "unseen_pending", "memory_appended"):
        assert name not in caller


async def test_the_turn_facts_round_trip_through_the_store(thread):
    await _seed(
        _client(
            "c1",
            T + 1,
            target_action="taken",
            unseen_pending=["c0"],
            memory_appended=_stamp({"c0": ["user", "assistant"]}),
        ),
        _client("c2", T + 2, status="pending", target_action=None),
    )
    stamped = await _store().get_record("c1")
    plain = await _store().get_record("c2")
    assert stamped is not None
    assert plain is not None

    def _facts(record: ConversationRecord) -> tuple[object, ...]:
        return (
            record.target_action,
            record.target_kind,
            record.target_name,
            record.unseen_pending,
            record.memory_appended,
        )

    assert _facts(stamped) == ("taken", "agent", "echo", ["c0"], _stamp({"c0": ["user", "assistant"]}))
    assert _facts(plain) == (None, None, None, None, None)


def _ended(record: ConversationRecord, ending: str) -> ConversationRecord:
    """``record`` carrying the outcome ``ending`` writes, as its writer completes it."""
    if ending == "complete_turn":
        return record.model_copy(update={**_OUTCOMES["answered"], "answer": "done", "target_action": "started"})
    if ending == "complete_silent":
        return record.model_copy(update={**_OUTCOMES["silent"], "target_action": "none"})
    return record.model_copy(update={**_OUTCOMES["superseded"], "successor_id": "c9"})


@pytest.mark.parametrize("ending", ["complete_turn", "complete_silent", "supersede_record", "redrive"])
async def test_memory_appended_survives_every_ending_of_its_turn(thread, ending):
    await _seed(_client("c1", T + 1, status="pending", target_action=None))
    store = _store()
    await store.mark_memory_appended("c1", _stamp({"c0": ["user", "assistant"]}))
    pending = await store.get_record("c1")
    assert pending is not None
    if ending == "redrive":
        await redrive_module._fail_stranded_turn(store, pending)
    else:
        assert await getattr(store, ending)(_ended(pending, ending)) == 1
    ended = await store.get_record("c1")
    assert ended is not None
    assert ended.delivery_status is not DeliveryStatus.ACCEPTED
    assert ended.memory_appended == _stamp({"c0": ["user", "assistant"]})


async def test_memory_appended_on_a_gone_record_raises(thread):
    with pytest.raises(RuntimeError, match="gone"):
        await _store().mark_memory_appended("never-written", _stamp({"c0": ["user"]}))


# -- a person thread is one target's ------------------------------------------------------


def _relay_route() -> ConversationRoute:
    return ChannelConversationRoute(
        route_name="relay-line",
        door="channel",
        target_kind="agent",
        target_name="relay",
        execution_key="svc",
        channel="twilio",
        our_identity="+15550003333",
        execution_key_fingerprint="fp-1",
    )


class _RelayAgent(_ScriptedAgent):
    tool_name = "relay"


def _linked_person(person_id: str, target_name: str, route_name: str, our_identity: str) -> Person:
    now = datetime.now(UTC)
    return Person(
        person_id=person_id,
        target_kind="agent",
        target_name=target_name,
        created_at=now,
        addresses=[
            PersonAddress(
                door="channel",
                routes=[route_name],
                channel="twilio",
                our_identity=our_identity,
                address="+15550002222",
                linked_at=now,
            ),
            PersonAddress(door="api", routes=[f"{route_name}-api"], address="alice", linked_at=now),
        ],
    )


async def test_a_completed_turn_of_one_target_never_stops_the_walk_of_another(env, monkeypatch):
    # One participant reaches two targets' routes; a person is a person of ONE target, so each
    # target's turns land on that target's own person thread and neither walk reads the other's.
    env.seed_route("line")
    env.seed_route("relay-line")
    for target_name in ("echo", "relay"):
        env.seed_target_config(
            TargetConversationConfig(target_kind="agent", target_name=target_name, multichannel=True)
        )
    echo_person = _linked_person("p-echo", "echo", "line", "+15550001111")
    relay_person = _linked_person("p-relay", "relay", "relay-line", "+15550003333")
    env.seed_person(echo_person)
    env.seed_person(relay_person)
    echo, relay = _ScriptedAgent(), _RelayAgent(RuntimeError("model down"))
    _wire_agent(monkeypatch, echo, relay, routes=(_agent_route(), _relay_route()))

    relay_failed = await _turn("to relay", "PID1", our_identity="+15550003333")
    echo_answered = await _turn("to echo", "PID2")
    await _turn("relay again", "PID3", our_identity="+15550003333")

    assert relay_failed.thread_id == person_thread_id("p-relay")
    assert echo_answered.thread_id == person_thread_id("p-echo")
    assert echo_answered.answer_status == "answered"
    # The relay's next turn still owes its own failed line: the echo's completed turn is not its stop.
    assert relay.events == [
        ("run", "to relay"),
        ("append", (person_thread_id("p-relay"), [{"role": "assistant", "content": relay_failed.answer}])),
        ("run", "relay again"),
    ]
    assert echo.events == [("run", "to echo")]
