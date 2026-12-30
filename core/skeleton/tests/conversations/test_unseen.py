"""``turn.unseen``: the thread's records the target has not seen, read at the start of every turn.

The unseen of a thread is its records newer than the target's newest completed turn, oldest first,
without the turn's own batch, projected as the participant saw them. The cases below cover one
classification rule each, the bounded walk, the person thread and the block's shape, then the turn
chokepoint: a turn after a failed turn reads that turn's line, and a failed read is a client-safe
error outcome.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from tai42_contract.conversations import (
    ConversationRoute,
    Person,
    PersonAddress,
    TargetConversationConfig,
    channel_door,
)
from tai42_contract.interactions import (
    ParkedEntryGoneError,
    VisitAct,
    VisitOutcome,
)

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations import turn as turn_module
from tai42_skeleton.conversations.models import (
    ConversationRecord,
    DeliveryStatus,
    TurnTarget,
)
from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.thread_ids import person_thread_id
from tai42_skeleton.conversations.turn import redrive as redrive_module
from tai42_skeleton.conversations.turn import unseen as unseen_module
from tai42_skeleton.interactions import hand_over as hand_over_module

from .conftest import (
    DeclaresNoRunKind,
    FakeChannel,
    FakeManager,
    _settle,
    _store,
    _tool_channel_route,
    _wire,
    _wire_tool,
    serve_tool,
    standing_person,
)
from .pairing_harness import person_store
from .thread_records import THREAD, THREAD_BASE_EPOCH, client_record, operator_record, seed, send_record

# The target the ``line`` route binds, and another target a route may move to.
ECHO: TurnTarget = ("tool", "echo")
PRIOR: TurnTarget = ("tool", "prior")
# A batch key newer than every seeded record: no record is a queued follower.
_NO_FOLLOWERS = (THREAD_BASE_EPOCH + 10_000, "")


def _line_route(route_name: str = "line", *, target_name: str = "echo") -> ConversationRoute:
    return _tool_channel_route(route_name, target_name=target_name)


def _client(
    message_id: str, at: float, *, status: str = "answered", target_action: str | None = "started", **over: Any
) -> ConversationRecord:
    """A participant's record with the outcome ``status`` names; a record a turn ran for is the route target's."""
    target = ECHO if target_action is not None else None
    return client_record(message_id, at, status=status, target=target, target_action=target_action, **over)


def _operator(
    message_id: str,
    at: float,
    *,
    send: bool = True,
    status: str = "answered",
    target: TurnTarget = ECHO,
    **over: Any,
) -> ConversationRecord:
    """An operator record: a hand send, or (``send=False``) a parked turn's late completion of ``target``."""
    return operator_record(message_id, at, operator_send=send, target=None if send else target, status=status, **over)


@pytest.fixture
def thread(conversations_env, monkeypatch):
    """The real record store on the faked redis, behind a manager serving one tool route."""
    conversations_env.seed_route("line")
    conversations_env.seed_route("other")
    manager = FakeManager(_line_route(), _line_route("other"))
    _wire(monkeypatch, manager)
    return manager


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


def _entries(unseen: unseen_module.ThreadUnseen) -> list[dict[str, Any]]:
    """The ``entries`` list of ``unseen``'s block."""
    return cast("list[dict[str, Any]]", unseen.block()["entries"])


# -- the classification, one rule per case -------------------------------------------------


@pytest.mark.parametrize("stop_status", ["answered", "silent"])
async def test_the_target_completed_turn_is_the_stop(thread, stop_status):
    await seed(
        _client("c0", THREAD_BASE_EPOCH, status="error"),
        _client("c1", THREAD_BASE_EPOCH + 1, status=stop_status),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c2"]
    assert unseen.truncated is False


async def test_the_turn_own_batch_is_skipped(thread):
    await seed(
        _client("c1", THREAD_BASE_EPOCH + 1),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
        _client("s1", THREAD_BASE_EPOCH + 3, status="superseded", target_action=None, successor_id="c4"),
        _client("c4", THREAD_BASE_EPOCH + 4, status="pending", target_action=None),
    )
    unseen = await _read(skip=("s1", "c4"), after=(THREAD_BASE_EPOCH + 4, "c4"))
    assert _ids(unseen) == ["c2"]


async def test_a_late_completion_is_its_target_own_output_and_the_parked_turn_is_the_stop(thread):
    # ``p`` parked; while its run was parked an operator sent ``o`` and a turn ``e`` failed; the run
    # then resumed and its late reply ``late`` was delivered.
    await seed(
        _client("c0", THREAD_BASE_EPOCH, status="error"),
        _client("p", THREAD_BASE_EPOCH + 1, status="silent", unseen_pending=[]),
        _operator("o", THREAD_BASE_EPOCH + 2),
        _client("e", THREAD_BASE_EPOCH + 3, status="error"),
        _operator("late", THREAD_BASE_EPOCH + 4, send=False),
    )
    unseen = await _read()
    assert _ids(unseen) == ["o", "e"]
    assert _ids(await _read(target=PRIOR)) == ["c0", "p", "o", "e", "late"]


async def test_a_failed_late_completion_is_unseen(thread):
    await seed(
        _client("c1", THREAD_BASE_EPOCH + 1, status="silent"),
        _operator("late", THREAD_BASE_EPOCH + 2, send=False, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["late"]
    [entry] = _entries(unseen)
    assert entry["outcome"] == {"status": "error", "answer": "line late", "parts": None}


@pytest.mark.parametrize(
    ("completion", "assistant_lines"),
    [
        pytest.param({"status": "error"}, ["line o1"], id="failed"),
        pytest.param({"status": None, "answer": None, "delivery_status": DeliveryStatus.SILENT}, [], id="silent"),
        pytest.param({"target": PRIOR}, ["line o1"], id="of another target"),
    ],
)
async def test_a_late_completion_of_an_event_turn_adds_no_participant_line(thread, completion, assistant_lines):
    """The completion carries its turn's kind and no event: the thread is read past it."""
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _operator("o1", THREAD_BASE_EPOCH + 1, send=False, inbound_kind="event", **completion),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["o1", "c2"]
    assert [(line.role, line.content) for line in unseen.lines if line.record_id == "o1"] == [
        ("assistant", content) for content in assistant_lines
    ]


@pytest.mark.parametrize(
    ("status", "target_action"),
    [("silent", "none"), ("answered", "none"), ("error", None), ("error", "started"), ("answered", "taken")],
    ids=["manual-turn", "turn-without-target", "stranded-redrive", "failed-turn", "taken-outcome"],
)
async def test_a_turn_the_target_did_not_complete_is_unseen(thread, status, target_action):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status=status, target_action=target_action),
    )
    assert _ids(await _read()) == ["c1"]


async def test_two_consecutive_failed_turns_are_both_unseen_oldest_first(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="error"),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["c1", "c2"]
    assert [entry["id"] for entry in _entries(unseen)] == ["c1", "c2"]


async def test_a_stranded_intake_older_than_the_lead_is_reported_pending(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="pending", target_action=None),
        _client("c2", THREAD_BASE_EPOCH + 2, status="pending", target_action=None),
    )
    unseen = await _read(skip=("c2",), after=(THREAD_BASE_EPOCH + 2, "c2"))
    assert _ids(unseen) == ["c1"]
    [entry] = _entries(unseen)
    assert entry["target_action"] is None
    assert entry["outcome"] == {"status": None, "answer": None, "parts": None}


async def test_a_queued_follower_is_never_unseen(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="error"),
        _client("lead", THREAD_BASE_EPOCH + 2, status="pending", target_action=None),
        _client("next", THREAD_BASE_EPOCH + 3, status="pending", target_action=None),
    )
    unseen = await _read(skip=("lead",), after=(THREAD_BASE_EPOCH + 2, "lead"))
    assert _ids(unseen) == ["c1"]


async def test_an_operator_send_is_unseen(thread):
    await seed(_client("c0", THREAD_BASE_EPOCH), _operator("op1", THREAD_BASE_EPOCH + 1))
    assert _ids(await _read()) == ["op1"]


async def test_a_send_outside_any_turn_is_unseen(thread):
    await seed(_client("c0", THREAD_BASE_EPOCH), send_record("s1", THREAD_BASE_EPOCH + 1))
    assert _ids(await _read()) == ["s1"]


async def test_a_send_inside_a_failed_turn_is_surfaced_with_it(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="error"),
        send_record("s1", THREAD_BASE_EPOCH + 1.5, turn="c1"),
    )
    assert _ids(await _read()) == ["c1", "s1"]


async def test_a_send_inside_a_completed_turn_is_not_surfaced(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH, status="error"),
        _client("c1", THREAD_BASE_EPOCH + 1),
        send_record("s1", THREAD_BASE_EPOCH + 1.5, turn="c1"),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    assert _ids(await _read()) == ["c2"]


@pytest.mark.parametrize(
    ("successor_status", "expected"),
    [("error", ["m1", "c2"]), ("answered", [])],
    ids=["successor-unseen", "successor-completed"],
)
async def test_a_merged_record_rides_with_its_successor(thread, successor_status, expected):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("m1", THREAD_BASE_EPOCH + 1, status="merged", target_action=None, successor_id="c2"),
        _client("c2", THREAD_BASE_EPOCH + 2, status=successor_status),
    )
    assert _ids(await _read()) == expected


async def test_a_message_a_newer_one_stopped_is_unseen_where_the_turn_does_not_carry_it(thread):
    # Under ``deliver: "one"`` the newer message's turn carries itself alone: the stopped message is its line.
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("s1", THREAD_BASE_EPOCH + 1, status="superseded", target_action=None, successor_id="c2"),
        _client("c2", THREAD_BASE_EPOCH + 2, status="pending", target_action=None),
    )
    assert _ids(await _read(skip=("c2",), after=(THREAD_BASE_EPOCH + 2, "c2"))) == ["s1"]


async def test_a_message_overtaken_by_an_overtaken_message_is_unseen_as_the_one_that_overtook_it(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("s1", THREAD_BASE_EPOCH + 1, status="superseded", target_action=None, successor_id="s2"),
        send_record("d1", THREAD_BASE_EPOCH + 1.5, turn="s1"),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target_action=None, successor_id="c4"),
        _client("m3", THREAD_BASE_EPOCH + 3, status="merged", target_action=None, successor_id="s2"),
        _client("c4", THREAD_BASE_EPOCH + 4, status="pending", target_action=None),
    )
    unseen = await _read(skip=("c4",), after=(THREAD_BASE_EPOCH + 4, "c4"))
    assert _ids(unseen) == ["s1", "d1", "s2", "m3"]
    assert [line.content for line in unseen.lines if line.role == "user"] == ["text s1", "text s2", "text m3"]


async def test_a_message_overtaken_twice_is_no_line_where_the_turn_that_ended_the_chain_received_it(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("s1", THREAD_BASE_EPOCH + 1, status="superseded", target_action=None, successor_id="s2"),
        _client("s2", THREAD_BASE_EPOCH + 2, status="superseded", target_action=None, successor_id="c3"),
        _client("c3", THREAD_BASE_EPOCH + 3, status="error"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["s1", "s2", "c3"]
    assert [(line.record_id, line.role) for line in unseen.lines] == [("c3", "assistant")]


async def test_an_entry_carries_its_message_s_own_params(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="error", inbound_params={"ref": "r-1"}),
    )
    [entry] = _entries(await _read())
    assert entry["inbound"]["params"] == {"ref": "r-1"}


async def test_a_send_inside_the_turn_s_own_record_stays_the_turn_s(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c2", THREAD_BASE_EPOCH + 2, status="pending", target_action=None),
        send_record("d3", THREAD_BASE_EPOCH + 3, turn="c2"),
    )
    assert _ids(await _read(skip=("c2",), after=(THREAD_BASE_EPOCH + 2, "c2"))) == []


async def test_the_first_turn_after_a_greeting_only_turn_reads_it(thread):
    # The thread's only record is a turn answered by a platform line with no target run.
    await seed(_client("c1", THREAD_BASE_EPOCH + 1, target_action="none"))
    unseen = await _read()
    assert _ids(unseen) == ["c1"]


async def test_a_person_thread_reads_every_route_the_person_spans(thread, conversations_env):
    person = standing_person("15550002222", "line", "other")
    conversations_env.seed_person(person)
    person_thread = person_thread_id(person.person_id)
    await seed(
        _client("r1", THREAD_BASE_EPOCH + 1, thread_id=person_thread),
        _client("r2", THREAD_BASE_EPOCH + 2, route_name="other", thread_id=person_thread, status="error"),
        _client("r3", THREAD_BASE_EPOCH + 3, thread_id=person_thread, status="silent", target_action="none"),
    )
    assert _ids(await _read(thread_id=person_thread)) == ["r2", "r3"]


async def test_an_absorbed_person_s_thread_is_read_across_the_routes_its_survivor_spans(thread, conversations_env):
    survivor = standing_person("15550002222", "line", "other")
    conversations_env.seed_person(survivor)
    conversations_env.seed_person(standing_person("p-absorbed", "line"))
    absorbed_thread = person_thread_id("p-absorbed")
    await seed(
        _client("r1", THREAD_BASE_EPOCH + 1, thread_id=absorbed_thread, status="error"),
        _client("r2", THREAD_BASE_EPOCH + 2, route_name="other", thread_id=absorbed_thread, status="error"),
        _client("s1", THREAD_BASE_EPOCH + 3, thread_id=person_thread_id(survivor.person_id), status="error"),
    )
    assert (await person_store().merge("p-absorbed", survivor.person_id)).person_id == survivor.person_id
    assert _ids(await _read(thread_id=absorbed_thread)) == ["r1", "r2"]


async def test_a_thread_naming_no_person_fails_the_read(thread):
    with pytest.raises(RuntimeError, match="names person 'p-nobody', which does not exist"):
        await _read(thread_id=person_thread_id("p-nobody"))


async def test_a_walk_past_the_budget_is_truncated_and_warned(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)
    await seed(*(_client(f"c{n}", THREAD_BASE_EPOCH + n, status="error") for n in range(5)))
    with caplog.at_level(logging.WARNING):
        unseen = await _read()
    assert unseen.truncated is True
    assert _ids(unseen) == ["c2", "c3", "c4"]
    assert unseen.block()["truncated"] is True
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("line" in message and THREAD in message for message in warnings)


async def test_a_reread_past_the_budget_warns_with_the_unseen_records_handed(thread, monkeypatch, caplog):
    monkeypatch.setattr(records_module, "_FILTER_RECORD_SCAN", 3)
    await seed(
        *(_client(f"a{n}", THREAD_BASE_EPOCH + n, status="pending", target_action=None) for n in range(1, 4)),
        _client("s", THREAD_BASE_EPOCH + 4, unseen_pending=["a1", "a2", "a3"]),
        _client("x", THREAD_BASE_EPOCH + 5, status="error"),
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
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("c1", THREAD_BASE_EPOCH + 1, status="error"),
        _operator("op2", THREAD_BASE_EPOCH + 2),
        _client(
            "e3",
            THREAD_BASE_EPOCH + 3,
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
                "target_kind": "tool",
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
                "target_kind": "tool",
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


async def test_a_turn_after_a_failed_turn_receives_the_failed_line(conversations_env, monkeypatch):
    conversations_env.seed_route("tool-line")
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


async def test_an_unseen_read_that_fails_is_a_client_safe_error(conversations_env, monkeypatch):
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


# -- what the visit did with the target ----------------------------------------------------


async def _turn(text: str, provider_message_id: str, *, our_identity: str = "+15550001111") -> ConversationRecord:
    message_id = await _accept(text, provider_message_id, our_identity=our_identity)
    await _settle()
    record = await _store().get_record(message_id)
    assert record is not None
    return record


class _ScriptedTools(DeclaresNoRunKind):
    """A registry of tools that answer or raise in the order given, then echo.

    ``calls`` logs each dispatch as its tool, its message and the ids its ``turn.unseen`` lists.
    """

    def __init__(self, *runs: str | Exception) -> None:
        self.calls: list[tuple[str, str, list[str]]] = []
        self._runs = list(runs)

    async def run_tool(self, key: str, arguments: dict, *, offload_sync: bool = False, extras=None, retry=None) -> str:
        message = arguments["message"]
        self.calls.append((key, message, [entry["id"] for entry in arguments["turn"]["unseen"]["entries"]]))
        result = self._runs.pop(0) if self._runs else f"echo: {message}"
        if isinstance(result, Exception):
            raise result
        return result


def _wire_scripted(monkeypatch, tools: _ScriptedTools, *routes: ConversationRoute) -> None:
    _wire(monkeypatch, FakeManager(*(routes or (_line_route(),))), FakeChannel())
    serve_tool(monkeypatch, tools)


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


async def test_a_cancel_only_visit_records_none_and_is_unseen(conversations_env, monkeypatch):
    conversations_env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda kwargs: "unused")
    _visiting(
        monkeypatch,
        hand_over_module,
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


async def test_a_taken_finished_outcome_is_unseen(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wire_scripted(monkeypatch, _ScriptedTools())
    _visiting(
        monkeypatch,
        hand_over_module,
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


async def test_a_resumed_answered_turn_is_the_stop(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wire_scripted(monkeypatch, _ScriptedTools())
    _visiting(
        monkeypatch,
        hand_over_module,
        _act("resume", "before"),
        _act("resume"),
        ends=VisitOutcome(action="resumed", kind="result", result="resumed answer"),
    )

    record = await _turn("yes", "PID1")

    assert record.answer_status == "answered"
    assert record.target_action == "resumed"
    assert _ids(await _read()) == []


async def test_a_resume_claim_that_never_committed_records_none(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    _wire_scripted(monkeypatch, _ScriptedTools())
    _visiting(monkeypatch, hand_over_module, _act("resume", "before"), ends=ParkedEntryGoneError("claim lost its race"))

    record = await _turn("yes", "PID1")

    assert record.answer_status == "error"
    assert record.target_action == "none"


async def test_a_started_tool_turn_records_started(conversations_env, monkeypatch):
    conversations_env.seed_route("tool-line")
    _wire(monkeypatch, FakeManager(_tool_channel_route()), FakeChannel())
    _wire_tool(monkeypatch, lambda kwargs: "ok")

    record = await _turn("hi", "PID1")

    assert record.answer_status == "answered"
    assert record.target_action == "started"


# -- below the stop: what the stop's own read left pending ----------------------------------


async def test_a_message_failed_in_place_after_the_stop_reaches_the_next_turn(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    await seed(
        _client("c0", THREAD_BASE_EPOCH), _client("c1", THREAD_BASE_EPOCH + 1, status="pending", target_action=None)
    )
    tools = _ScriptedTools()
    _wire_scripted(monkeypatch, tools)

    first = await _turn("first", "PID1")
    stranded = await _store().get_record("c1")
    assert stranded is not None
    await redrive_module._complete_stranded_turn(_store(), stranded)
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
    assert tools.calls == [("echo", "first", ["c1"]), ("echo", "second", ["c1"])]
    assert second.unseen_pending == []


async def test_a_message_still_pending_is_listed_at_every_turn_until_it_settles(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    await seed(
        _client("c0", THREAD_BASE_EPOCH), _client("c1", THREAD_BASE_EPOCH + 1, status="pending", target_action=None)
    )
    tools = _ScriptedTools()
    _wire_scripted(monkeypatch, tools)

    first = await _turn("first", "PID1")
    second = await _turn("second", "PID2")
    still_pending = await _read()
    stranded = await _store().get_record("c1")
    assert stranded is not None
    await redrive_module._complete_stranded_turn(_store(), stranded)
    failed = await _store().get_record("c1")
    assert failed is not None
    third = await _turn("third", "PID3")

    assert (first.unseen_pending, second.unseen_pending, third.unseen_pending) == (["c1"], ["c1"], [])
    assert _ids(still_pending) == ["c1"]
    assert _entries(still_pending)[0]["outcome"]["status"] is None
    assert tools.calls == [("echo", "first", ["c1"]), ("echo", "second", ["c1"]), ("echo", "third", ["c1"])]


@pytest.mark.parametrize(
    ("older_status", "expected_ids"),
    [
        ("error", ["a"]),
        ("answered", []),
    ],
    ids=["older-turn-failed", "older-turn-answered"],
)
async def test_an_older_turn_that_completes_after_a_newer_one(thread, older_status, expected_ids):
    # ``b`` won the thread before the older ``a`` and listed it pending; ``a`` then ran and completed.
    await seed(
        _client("c0", THREAD_BASE_EPOCH),
        _client("a", THREAD_BASE_EPOCH + 1, status=older_status),
        _client("b", THREAD_BASE_EPOCH + 2, unseen_pending=["a"]),
    )
    unseen = await _read()
    assert _ids(unseen) == expected_ids


# -- whose turn it is -------------------------------------------------------------------------


async def test_a_route_moved_to_another_target_hands_it_the_whole_thread(thread):
    await seed(
        _client("a0", THREAD_BASE_EPOCH, target_kind="tool", target_name="prior"),
        _client("a1", THREAD_BASE_EPOCH + 1, target_kind="tool", target_name="prior"),
    )
    unseen = await _read()
    assert _ids(unseen) == ["a0", "a1"]
    # Each entry names the target its turn ran against, so the new target reads it as another's turn.
    entries = cast(list[dict[str, object]], unseen.block()["entries"])
    assert [(entry["target_kind"], entry["target_name"]) for entry in entries] == [("tool", "prior")] * 2


async def test_a_route_moved_back_stops_at_its_target_own_last_turn(thread):
    await seed(
        _client("a0", THREAD_BASE_EPOCH, target_kind="tool", target_name="prior"),
        _client("b1", THREAD_BASE_EPOCH + 1),
        _client("b2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    assert _ids(await _read(target=PRIOR)) == ["b1", "b2"]
    assert _ids(await _read()) == ["b2"]


async def test_a_retargeted_route_hands_the_new_target_the_old_target_turns(conversations_env, monkeypatch):
    conversations_env.seed_route("line")
    tools = _ScriptedTools()
    _wire_scripted(monkeypatch, tools, _line_route(target_name="prior"))
    first = await _turn("first", "PID1")
    _wire_scripted(monkeypatch, tools)
    second = await _turn("second", "PID2")

    assert (first.target_kind, first.target_name, first.target_action) == (*PRIOR, "started")
    assert (second.target_kind, second.target_name) == ECHO
    assert tools.calls == [("prior", "first", []), ("echo", "second", [first.message_id])]


async def test_a_late_completion_is_its_own_target_line_and_another_target_unseen(thread):
    await seed(
        _client("c0", THREAD_BASE_EPOCH, status="error"),
        _operator("done", THREAD_BASE_EPOCH + 1, send=False),
        _client("c2", THREAD_BASE_EPOCH + 2, status="error"),
    )
    assert _ids(await _read()) == ["c0", "c2"]
    assert _ids(await _read(target=PRIOR)) == ["c0", "done", "c2"]


@pytest.mark.parametrize(
    ("m2_status", "expected_pending"),
    [("error", []), ("pending", ["m2"])],
    ids=["failed-in-place", "still-pending"],
)
async def test_what_the_parked_turn_left_pending_is_reread_past_its_late_completion(
    thread, m2_status, expected_pending
):
    await seed(
        _client("m2", THREAD_BASE_EPOCH + 1, status=m2_status, target_action=None),
        _client("p", THREAD_BASE_EPOCH + 2, status="silent", unseen_pending=["m2"]),
        _operator("late", THREAD_BASE_EPOCH + 3, send=False),
    )
    unseen = await _read()
    assert _ids(unseen) == ["m2"]
    assert unseen.pending_ids == expected_pending


# -- the record fields ----------------------------------------------------------------------


async def test_the_turn_facts_are_on_the_admin_view_only(thread):
    record = _client("c1", THREAD_BASE_EPOCH + 1, unseen_pending=["c0"])
    view = record.view()
    assert (view["target_action"], view["target_kind"], view["target_name"]) == ("started", "tool", "echo")
    assert view["unseen_pending"] == ["c0"]
    caller = record.caller_view()
    for name in ("target_action", "target_kind", "target_name", "unseen_pending"):
        assert name not in caller


async def test_the_turn_facts_round_trip_through_the_store(thread):
    await seed(
        _client(
            "c1",
            THREAD_BASE_EPOCH + 1,
            target_action="taken",
            unseen_pending=["c0"],
        ),
        _client("c2", THREAD_BASE_EPOCH + 2, status="pending", target_action=None),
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
        )

    assert _facts(stamped) == ("taken", "tool", "echo", ["c0"])
    assert _facts(plain) == (None, None, None, None)


# -- a person thread is one target's ------------------------------------------------------


def _linked_person(person_id: str, target_name: str, route_name: str, our_identity: str) -> Person:
    now = datetime.now(UTC)
    return Person(
        person_id=person_id,
        target_kind="tool",
        target_name=target_name,
        created_at=now,
        addresses=[
            PersonAddress(
                door=channel_door("twilio"),
                routes=[route_name],
                our_identity=our_identity,
                address="+15550002222",
                linked_at=now,
            ),
            PersonAddress(
                door="api:conversations-messages", routes=[f"{route_name}-api"], address="alice", linked_at=now
            ),
        ],
    )


async def test_a_completed_turn_of_one_target_never_stops_the_walk_of_another(conversations_env, monkeypatch):
    # One participant reaches two targets' routes; a person is a person of ONE target, so each
    # target's turns land on that target's own person thread and neither walk reads the other's.
    conversations_env.seed_route("line")
    conversations_env.seed_route("relay-line")
    for target_name in ("echo", "relay"):
        conversations_env.seed_target_config(
            TargetConversationConfig(target_kind="tool", target_name=target_name, multichannel=True)
        )
    echo_person = _linked_person("p-echo", "echo", "line", "+15550001111")
    relay_person = _linked_person("p-relay", "relay", "relay-line", "+15550003333")
    conversations_env.seed_person(echo_person)
    conversations_env.seed_person(relay_person)
    relay_route = _tool_channel_route("relay-line", "+15550003333", target_name="relay")
    tools = _ScriptedTools(RuntimeError("tool down"))
    _wire_scripted(monkeypatch, tools, _line_route(), relay_route)

    relay_failed = await _turn("to relay", "PID1", our_identity="+15550003333")
    echo_answered = await _turn("to echo", "PID2")
    await _turn("relay again", "PID3", our_identity="+15550003333")

    assert relay_failed.thread_id == person_thread_id("p-relay")
    assert echo_answered.thread_id == person_thread_id("p-echo")
    assert echo_answered.answer_status == "answered"
    # The relay's next turn still owes its own failed line: the echo's completed turn is not its stop.
    assert tools.calls == [
        ("relay", "to relay", []),
        ("echo", "to echo", []),
        ("relay", "relay again", [relay_failed.message_id]),
    ]
