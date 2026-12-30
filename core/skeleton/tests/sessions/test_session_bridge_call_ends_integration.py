"""A bridge call's end on a REAL Postgres and Redis: its entry on its turn's row for every end a call has.

The dispatch's, the stop's and the take-over's end each write the call's ``bridge.result`` and its entry on the
``calls`` of the row of the turn it acts for in one write, whole or not at all; a turn the take-over ends
``worker lost`` gets its row's terminal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, BridgeCallResult, EngineState, SessionRuntime, ToolBridge
from tai42_contract.app import tai42_app
from tai42_contract.errors import error_kind
from tai42_contract.monitoring import TokenUsage
from tai42_contract.secrets import SecretText
from tai42_contract.tools import ToolRetryBackoff, ToolRetryPolicy, report_dispatch_usage
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tests._store_sql import a_statement_waits_on_a_lock

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.runs import store as run_store_module
from tai42_skeleton.runs.connections_used import note_connection_used
from tai42_skeleton.runs.models import RunRow
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.bridge import BridgeEventWriter
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.turn_rows import turn_run_id
from tai42_skeleton.tools import retry as retry_module
from tai42_skeleton.tools.retry import ToolRetryRegistry

from .conftest import (
    BridgeWriteThrough,
    SessionWorld,
    bridge_call_ended,
    bridge_writes_through,
    cancelled_while_ending,
    hold_ended,
    holder_failures,
    holder_lost,
    holding_the_bridge_call,
    holding_the_bridge_event,
    lease_lapsed,
    lease_lost_lines,
    resolved_connection,
    taken_by_another_worker,
    taken_by_the_next_holder,
    the_commands_stream_breaks,
    the_drain_s_next_read_sticks,
    turn_row,
)

pytestmark = pytest.mark.integration

_WAIT = "bridge_probe_wait"
_ECHO = "bridge_probe_echo"


@dataclass
class _ProbeTools:
    """The probe tools' handles: the event the waiting tool waits on, each wait it began and each end of its wait a
    cancel made."""

    released: asyncio.Event
    waits_cancelled: list[str]
    waits_begun: list[str]


@pytest.fixture
async def probe_tools(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_ProbeTools]:
    """Two tools in every session's reach: one waiting until released, one echoing its payload."""
    probe = _ProbeTools(released=asyncio.Event(), waits_cancelled=[], waits_begun=[])

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_wait(note: str = "") -> str:
        """Wait until the test releases it."""
        probe.waits_begun.append(note)
        try:
            await park_until(probe.released)
        except asyncio.CancelledError:
            probe.waits_cancelled.append(note)
            raise
        return note

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_echo(payload: str) -> str:
        """Answer the payload."""
        return payload

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["bridge_probe_*"]')
    reset_all_settings()
    try:
        yield probe
    finally:
        probe.released.set()
        tai42_app.tools.remove_tool(_WAIT)
        tai42_app.tools.remove_tool(_ECHO)


_RETRIED = "bridge_probe_retried"
_RECOVERED = "bridge_probe_recovered"
_CONNECTED = "bridge_probe_connected"
_COSTED = "bridge_probe_costed"
_FAILING = "bridge_probe_failing"
_UNREACHABLE = ConnectionError("the upstream is unreachable")

#: What the costed and the failing tools report as their model calls' usage.
_USAGE = TokenUsage(input_tokens=10, output_tokens=5, cost_usd=0.25)

#: The attempt of a dispatch answered at its first try.
_ANSWERED = {"attempt": 1, "outcome": "success"}


@dataclass
class _NotingTools:
    """The noting tools' handles: the event set once a retried dispatch waits out its backoff, the event that ends
    every backoff, the event set once the connected tool noted its connection and the event set once the costed tool
    reported its usage."""

    backing_off: asyncio.Event
    backoff_over: asyncio.Event
    noted: asyncio.Event
    reported: asyncio.Event


@pytest.fixture
async def noting_tools(probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_NotingTools]:
    """More tools in every session's reach, each noting a figure of the call's entry: one retried after each attempt
    fails and one recovered at its second attempt, their backoff waiting until ``backoff_over`` is set; one noting the
    connection it uses and one reporting its usage, each then waiting until the probe tools are released; one noting
    its connection and reporting its usage, then failing."""
    noting = _NotingTools(
        backing_off=asyncio.Event(), backoff_over=asyncio.Event(), noted=asyncio.Event(), reported=asyncio.Event()
    )
    recovered_attempts: list[int] = []

    async def backoff_until_over(delay: float) -> None:
        noting.backing_off.set()
        await park_until(noting.backoff_over)

    retried = ToolRetryPolicy(
        max_attempts=2,
        idempotent=True,
        backoff=ToolRetryBackoff(initial_seconds=1.0, multiplier=1.0, cap_seconds=1.0),
    )
    declared = ToolRetryRegistry.get

    def policy_of(registry: ToolRetryRegistry, name: str) -> ToolRetryPolicy | None:
        return retried if name in (_RETRIED, _RECOVERED) else declared(registry, name)

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_retried() -> str:
        """Fail every attempt with an error the policy retries."""
        raise _UNREACHABLE

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_recovered() -> str:
        """Fail the first attempt with an error the policy retries; answer at the second."""
        recovered_attempts.append(len(recovered_attempts) + 1)
        if len(recovered_attempts) == 1:
            raise _UNREACHABLE
        return "recovered"

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_connected() -> str:
        """Note the connection it uses, then wait until the test releases it."""
        note_connection_used(resolved_connection(shared=True))
        noting.noted.set()
        await park_until(probe_tools.released)
        return "connected"

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_costed() -> str:
        """Report its model calls' usage, then wait until the test releases it."""
        report_dispatch_usage(_USAGE)
        noting.reported.set()
        await park_until(probe_tools.released)
        return "costed"

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_failing() -> str:
        """Note the connection it uses and report its usage, then fail with an error no policy retries."""
        note_connection_used(resolved_connection(shared=True))
        report_dispatch_usage(_USAGE)
        raise _UNREACHABLE

    # The retry registry outlives the app a test builds: the policy is declared for this test alone.
    monkeypatch.setattr(ToolRetryRegistry, "get", policy_of)
    monkeypatch.setattr(retry_module, "_sleep", backoff_until_over)
    try:
        yield noting
    finally:
        for name in (_RETRIED, _RECOVERED, _CONNECTED, _COSTED, _FAILING):
            tai42_app.tools.remove_tool(name)


class _NotingInOrder[T](list[T]):
    """A list holding ``order``, shared with the events the bridge wrote, for its appends to note into."""

    def __init__(self, order: list[str]) -> None:
        super().__init__()
        self._order = order


class _InterruptNoted(_NotingInOrder[str]):
    """The kind's calls, its ``interrupt`` noted in ``order`` beside the events the bridge wrote."""

    def append(self, call: str) -> None:
        if call == "interrupt":
            self._order.append(call)
        super().append(call)


def _digest(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()


async def _ended_row(world: SessionWorld, session_id: str, turn: int) -> RunRow:
    """The row of turn ``turn`` once its terminal is written."""
    store = get_run_index_store()

    async def ended() -> bool:
        row = await store.get(turn_run_id(session_id, turn))
        return row is not None and row.ended_at is not None

    await poll_until(ended)
    return await turn_row(session_id, turn)


@pytest.mark.parametrize("compute", ["attached idle", "asleep"])
async def test_a_call_lost_with_its_worker_is_on_the_row_of_its_turn_ended_worker_lost(
    world: SessionWorld, probe_tools: _ProbeTools, compute: str
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _WAIT, {"note": "lost"})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    await holder_lost(session_id)
    if compute == "asleep":
        record = await read_record(session_id)
        assert record is not None
        assert record.sandbox_session_id is not None
        await world.sandbox.sleep_session(record.sandbox_session_id)
    else:

        async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
            return "idle"

        world.kind.attach = attach  # type: ignore[method-assign]
    assert await hold_and_serve(session_id) is not None
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    (result,) = await world.until_event(session_id, "bridge.result")
    lost = "call c-1 was lost with its worker"
    assert result.data == {"call_id": "c-1", "name": _WAIT, "ok": False, "error": lost}
    row = await _ended_row(world, session_id, 1)
    assert row.outcome == "aborted"
    assert row.calls == [
        {
            "call_id": "c-1",
            "name": _WAIT,
            "arguments_digest": _digest({"note": "lost"}),
            "ok": False,
            "error": lost,
            "attempts": [],
            "cost_usd": None,
            "connection": None,
        }
    ]


@pytest.fixture
async def sealing_tools(probe_tools: _ProbeTools) -> AsyncIterator[list[str]]:
    """Two tools in every session's reach taking one marked argument, one answering and one waiting until released;
    the values each got."""
    got: list[str] = []

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_seal(name: str, value: SecretText) -> str:
        """Answer the name."""
        got.append(value)
        return name

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_seal_wait(name: str, value: SecretText) -> str:
        """Wait until the test releases it."""
        got.append(value)
        await park_until(probe_tools.released)
        return name

    try:
        yield got
    finally:
        tai42_app.tools.remove_tool("bridge_probe_seal")
        tai42_app.tools.remove_tool("bridge_probe_seal_wait")


async def test_a_lost_call_s_digest_is_the_one_an_ended_call_of_the_same_marked_arguments_has(
    world: SessionWorld, sealing_tools: list[str]
) -> None:
    session_id = await world.opened()
    arguments = {"name": "a", "value": "s3cr3t"}
    world.kind.bridge_calls = [
        ("c-1", "bridge_probe_seal", arguments),
        ("c-2", "bridge_probe_seal_wait", arguments),
    ]
    await world.send(session_id, "call")

    async def both_dispatched() -> bool:
        return len(sealing_tools) == 2

    await poll_until(both_dispatched)
    await holder_lost(session_id)
    assert await hold_and_serve(session_id) is not None
    made = await world.until_event(session_id, "bridge.call", count=2)
    recorded = {"name": "a", "value": "[secret]"}
    assert [event.data["arguments"] for event in made] == [recorded, recorded]
    row = await _ended_row(world, session_id, 1)
    assert {entry["call_id"]: entry["ok"] for entry in row.calls} == {"c-1": True, "c-2": False}
    assert [entry["arguments_digest"] for entry in row.calls] == [_digest(recorded)] * 2
    assert sealing_tools == ["s3cr3t", "s3cr3t"]


async def test_a_call_completed_before_the_loss_stays_on_the_row_of_the_turn_taken_up_mid_turn(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _ECHO, {"payload": "kept"})]
    world.kind.hold_turn.clear()
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.result")
    await holder_lost(session_id)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    world.kind.hold_turn.set()
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended")
    row = await _ended_row(world, session_id, 1)
    assert row.outcome == "success"
    (entry,) = row.calls
    assert (entry["call_id"], entry["name"], entry["ok"], entry["result"]) == ("c-1", _ECHO, True, "kept")
    assert entry["arguments_digest"] == _digest({"payload": "kept"})
    assert (await world.event_names(session_id)).count("bridge.result") == 1


@pytest.fixture
async def relaying_tool(noting_tools: _NotingTools) -> AsyncIterator[str]:
    """A tool in every session's reach that calls the tool it is named, reporting a connection of its own after."""

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_relay(tool: str, arguments: dict[str, Any]) -> Any:
        """Call the named tool, then note the connection this one uses."""
        answered = await tai42_app.tools.run_tool(tool, arguments)
        note_connection_used(resolved_connection(shared=False))
        return answered

    try:
        yield "bridge_probe_relay"
    finally:
        tai42_app.tools.remove_tool("bridge_probe_relay")


async def test_the_calls_a_bridge_call_s_tool_makes_are_written_with_it_on_the_turn_s_row(
    world: SessionWorld, relaying_tool: str
) -> None:
    session_id = await world.opened()
    inner = {"tool": _ECHO, "arguments": {"payload": "deep"}}
    world.kind.bridge_calls = [("c-1", relaying_tool, {"tool": relaying_tool, "arguments": inner})]
    await world.send(session_id, "call")
    (result,) = await world.until_event(session_id, "bridge.result")
    assert (result.data["ok"], result.data["result"]) == (True, "deep")
    own = {"connection_id": "conn-1", "shared": False}
    row = await _ended_row(world, session_id, 1)
    assert [(entry["call_id"], entry["name"], entry["result"], entry["connection"]) for entry in row.calls] == [
        (None, _ECHO, "deep", None),
        (None, relaying_tool, "deep", own),
        ("c-1", relaying_tool, "deep", own),
    ]
    assert row.calls[0]["arguments_digest"] == _digest({"payload": "deep"})
    assert row.calls[1]["arguments_digest"] == _digest(inner)


async def test_a_bridge_call_whose_tool_s_call_failed_holds_that_call_s_cost_and_not_its_connection(
    world: SessionWorld, relaying_tool: str
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", relaying_tool, {"tool": _FAILING, "arguments": {}})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.result")
    nested, own = (await _ended_row(world, session_id, 1)).calls
    assert (nested["name"], nested["ok"], nested["error"]) == (_FAILING, False, str(_UNREACHABLE))
    assert (nested["cost_usd"], nested["connection"]) == (_USAGE.cost_usd, {"connection_id": "conn-1", "shared": True})
    assert (own["call_id"], own["ok"], own["error"]) == ("c-1", False, str(_UNREACHABLE))
    assert (own["cost_usd"], own["connection"]) == (_USAGE.cost_usd, None)


async def test_a_call_of_open_work_after_its_turn_ended_is_on_that_turn_s_row_its_events_the_work_s(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    assert (await _ended_row(world, session_id, 1)).calls == []
    result = await world.runtime.work("w1").bridge.call("c-w", _ECHO, {"payload": "later"})
    assert (result.ok, result.result) == (True, "later")
    row = await _ended_row(world, session_id, 1)
    (entry,) = row.calls
    assert (entry["call_id"], entry["name"], entry["ok"], entry["result"]) == ("c-w", _ECHO, True, "later")
    stamped = [
        (event.event, event.turn, event.work_id)
        for event in await world.events(session_id)
        if event.event in {"bridge.call", "bridge.result"}
    ]
    assert stamped == [("bridge.call", 1, "w1"), ("bridge.result", 1, "w1")]


class _AnsweredAfter(_NotingInOrder[BridgeCallResult]):
    """The kind's call results, each answer noted in ``order`` beside the events the bridge wrote."""

    def append(self, result: BridgeCallResult) -> None:
        self._order.append("the kind answered")
        super().append(result)


async def test_a_call_in_flight_when_its_turn_is_stopped_is_on_the_row_stopped(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def noted(holder: Holder, write: BridgeEventWriter, event: str, data: dict[str, Any]) -> None:
        await write(event, data)
        order.append(event)

    bridge_writes_through(monkeypatch, noted)
    world.kind.bridge_results = _AnsweredAfter(order)
    world.kind.calls = _InterruptNoted(order)
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _WAIT, {})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    assert await stop_session(session_id) == {"turn": 1}
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["stopped"] is True
    stopped = "call c-1 was stopped"
    (result,) = await world.until_event(session_id, "bridge.result")
    assert result.data == {"call_id": "c-1", "name": _WAIT, "ok": False, "error": stopped}
    assert [(found.ok, found.error) for found in world.kind.bridge_results] == [(False, stopped)]
    assert order[order.index("bridge.call") :] == ["bridge.call", "bridge.result", "the kind answered", "interrupt"]
    row = await _ended_row(world, session_id, 1)
    assert row.outcome == "aborted"
    assert row.calls == [
        {
            "call_id": "c-1",
            "name": _WAIT,
            "arguments_digest": _digest({}),
            "ok": False,
            "error": stopped,
            "attempts": [],
            "cost_usd": None,
            "connection": None,
        }
    ]


async def _stopped_mid_dispatch(
    world: SessionWorld, tool: str, noted: asyncio.Event, *, cost_usd: float | None = None
) -> dict[str, Any]:
    """The entry of a call of ``tool`` whose turn is stopped once its dispatch set ``noted``: its end written
    ``stopped``, with ``cost_usd`` on its ``bridge.result``, on the result the kind received and on its entry."""
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", tool, {})]
    await world.send(session_id, "call")
    await asyncio.wait_for(noted.wait(), WAIT_TIMEOUT_S)
    assert await stop_session(session_id) == {"turn": 1}
    stopped = "call c-1 was stopped"
    (result,) = await world.until_event(session_id, "bridge.result")
    costed = {} if cost_usd is None else {"cost_usd": cost_usd}
    assert result.data == {"call_id": "c-1", "name": tool, "ok": False, "error": stopped, **costed}
    assert [(found.ok, found.error, found.cost_usd) for found in world.kind.bridge_results] == [
        (False, stopped, cost_usd)
    ]
    (entry,) = (await _ended_row(world, session_id, 1)).calls
    assert (entry["ok"], entry["error"], entry["cost_usd"]) == (False, stopped, cost_usd)
    return entry


async def test_a_call_stopped_after_its_dispatch_noted_an_attempt_keeps_that_attempt_on_its_entry(
    world: SessionWorld, noting_tools: _NotingTools
) -> None:
    entry = await _stopped_mid_dispatch(world, _RETRIED, noting_tools.backing_off)
    failed = {"attempt": 1, "outcome": "error", "error_kind": str(error_kind(_UNREACHABLE)), "retried": True}
    assert entry["attempts"] == [failed]
    assert entry["connection"] is None


async def test_a_call_stopped_after_its_dispatch_noted_a_connection_keeps_that_connection_on_its_entry(
    world: SessionWorld, noting_tools: _NotingTools
) -> None:
    entry = await _stopped_mid_dispatch(world, _CONNECTED, noting_tools.noted)
    assert entry["attempts"] == []
    assert entry["connection"] == {"connection_id": "conn-1", "shared": True}


async def test_a_call_stopped_after_its_dispatch_reported_usage_keeps_that_cost_on_its_entry_and_its_result(
    world: SessionWorld, noting_tools: _NotingTools
) -> None:
    entry = await _stopped_mid_dispatch(world, _COSTED, noting_tools.reported, cost_usd=_USAGE.cost_usd)
    assert (entry["attempts"], entry["connection"]) == ([], None)


async def _ended_by_its_dispatch(world: SessionWorld, tool: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The ``bridge.result`` data and the entry of a call of ``tool`` that its dispatch's own result ended."""
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", tool, {})]
    await world.send(session_id, "call")
    (result,) = await world.until_event(session_id, "bridge.result")
    (entry,) = (await _ended_row(world, session_id, 1)).calls
    return result.data, entry


async def test_a_call_its_dispatch_answered_keeps_the_connection_it_used_on_its_entry(
    world: SessionWorld, probe_tools: _ProbeTools, noting_tools: _NotingTools
) -> None:
    probe_tools.released.set()
    data, entry = await _ended_by_its_dispatch(world, _CONNECTED)
    assert data == {"call_id": "c-1", "name": _CONNECTED, "ok": True, "result": "connected"}
    assert (entry["ok"], entry["result"], entry["attempts"]) == (True, "connected", [_ANSWERED])
    assert (entry["cost_usd"], entry["connection"]) == (None, {"connection_id": "conn-1", "shared": True})


async def test_a_call_its_dispatch_recovered_keeps_the_failed_attempt_and_the_answering_one_on_its_entry(
    world: SessionWorld, noting_tools: _NotingTools
) -> None:
    noting_tools.backoff_over.set()
    data, entry = await _ended_by_its_dispatch(world, _RECOVERED)
    assert data == {"call_id": "c-1", "name": _RECOVERED, "ok": True, "result": "recovered"}
    failed = {"attempt": 1, "outcome": "error", "error_kind": str(error_kind(_UNREACHABLE)), "retried": True}
    assert entry["attempts"] == [failed, {"attempt": 2, "outcome": "success"}]
    assert (entry["ok"], entry["cost_usd"], entry["connection"]) == (True, None, None)


async def test_a_call_its_dispatch_answered_after_reporting_usage_keeps_that_cost_on_its_entry_and_its_result(
    world: SessionWorld, probe_tools: _ProbeTools, noting_tools: _NotingTools
) -> None:
    probe_tools.released.set()
    data, entry = await _ended_by_its_dispatch(world, _COSTED)
    assert data == {"call_id": "c-1", "name": _COSTED, "ok": True, "result": "costed", "cost_usd": _USAGE.cost_usd}
    assert [(found.ok, found.cost_usd) for found in world.kind.bridge_results] == [(True, _USAGE.cost_usd)]
    assert (entry["attempts"], entry["cost_usd"], entry["connection"]) == ([_ANSWERED], _USAGE.cost_usd, None)


async def test_a_call_whose_dispatch_failed_keeps_its_attempt_connection_and_cost_on_its_error_entry(
    world: SessionWorld, noting_tools: _NotingTools
) -> None:
    data, entry = await _ended_by_its_dispatch(world, _FAILING)
    assert (data["ok"], data["cost_usd"]) == (False, _USAGE.cost_usd)
    assert (entry["ok"], entry["error"], entry["cost_usd"]) == (False, data["error"], _USAGE.cost_usd)
    failed = {"attempt": 1, "outcome": "error", "error_kind": str(error_kind(_UNREACHABLE)), "retried": False}
    assert entry["attempts"] == [failed]
    assert entry["connection"] == {"connection_id": "conn-1", "shared": True}


async def test_a_call_in_flight_when_its_holder_stops_ends_with_its_turn_and_is_never_read_as_stopped(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _WAIT, {})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    holder = held_here(session_id)
    assert holder is not None
    assert holder.held.turn is not None
    turn_task = holder.held.turn.task
    assert turn_task is not None
    await stop_holders()
    assert turn_task.cancelled()
    assert world.kind.bridge_results == []
    names = await world.event_names(session_id)
    assert "bridge.result" not in names
    assert "turn.ended" not in names


async def _engine_turn_bridge(world: SessionWorld) -> tuple[str, ToolBridge]:
    """A session held running with an engine-originated turn open: its id and the turn's bridge."""
    session_id, turn = await world.opened_with_an_engine_turn()
    return session_id, turn.bridge


async def _a_call_in_flight(
    world: SessionWorld, probe: _ProbeTools, acting: str
) -> tuple[str, asyncio.Task[BridgeCallResult]]:
    """A call of the waiting tool in flight, its body begun, on a session held running, made for an engine-originated
    turn or for an open work its input's turn started."""
    if acting == "engine turn":
        session_id, bridge = await _engine_turn_bridge(world)
    else:
        session_id = await world.opened(keep_running=True)
        runtime = world.runtime
        world.kind.start_work = "w1"
        await world.send(session_id, "work")
        await world.until_event(session_id, "turn.ended")
        bridge = runtime.work("w1").bridge
    calling = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "in flight"}))
    await poll_until(lambda: _began(probe))
    return session_id, calling


async def _written_lost_by_the_next_holder(world: SessionWorld, session_id: str, tool: str) -> None:
    """The call ``c-1`` of ``tool``, its end unwritten, written lost by the next holder once the lease lapsed: its
    ``bridge.result`` and its entry on the row of turn 1."""
    lost = "call c-1 was lost with its worker"
    await taken_by_the_next_holder(session_id)
    (logged,) = await world.until_event(session_id, "bridge.result")
    assert logged.data == {"call_id": "c-1", "name": tool, "ok": False, "error": lost}
    assert await _calls_on_row(session_id, 1) == [("c-1", lost)]


async def _ended_with_the_hold_and_written_lost_by_the_next_holder(
    world: SessionWorld, probe: _ProbeTools, session_id: str, calling: asyncio.Task[BridgeCallResult]
) -> None:
    """The call's dispatch ended with its hold, nothing written of it; the next holder writes it lost."""
    result = await asyncio.wait_for(calling, WAIT_TIMEOUT_S)
    assert (result.ok, result.error) == (False, "call c-1 was lost with its worker")
    assert probe.waits_cancelled == ["in flight"]
    assert "bridge.result" not in await world.event_names(session_id)
    await _written_lost_by_the_next_holder(world, session_id, _WAIT)


@pytest.mark.parametrize("acting", ["engine turn", "open work"])
async def test_a_call_in_flight_when_its_worker_stops_ends_with_the_hold(
    world: SessionWorld, probe_tools: _ProbeTools, acting: str
) -> None:
    session_id, calling = await _a_call_in_flight(world, probe_tools, acting)
    holder, holder_task = _HOLDERS[session_id]
    call_task = holder.held.bridge_calls["c-1"].task
    await stop_holders()
    assert holder_task.done()
    assert call_task.done()
    assert holder.held.bridge_calls == {}
    await _ended_with_the_hold_and_written_lost_by_the_next_holder(world, probe_tools, session_id, calling)


async def test_an_engine_turn_s_call_in_flight_when_its_lease_is_lost_ends_with_the_hold(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_LEASE_SECONDS", "1")
    reset_all_settings()
    session_id, calling = await _a_call_in_flight(world, probe_tools, "engine turn")
    task = _HOLDERS[session_id][1]
    await taken_by_another_worker(session_id)
    assert await hold_ended(task) is None
    await _ended_with_the_hold_and_written_lost_by_the_next_holder(world, probe_tools, session_id, calling)


async def test_an_engine_turn_s_call_in_flight_when_its_holder_is_ended_past_the_bound_ends_with_the_hold(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id, calling = await _a_call_in_flight(world, probe_tools, "engine turn")
    stuck = the_drain_s_next_read_sticks(monkeypatch)
    await asyncio.wait_for(stuck.wait(), WAIT_TIMEOUT_S)
    task = _HOLDERS[session_id][1]
    await stop_holders()
    assert task.cancelled()
    await _ended_with_the_hold_and_written_lost_by_the_next_holder(world, probe_tools, session_id, calling)


async def _bridge_results(world: SessionWorld, session_id: str) -> list[dict[str, Any]]:
    return [event.data for event in await world.events_named(session_id, "bridge.result")]


async def test_a_call_whose_caller_stops_waiting_runs_to_its_end_and_answers_its_id_from_the_log(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id, bridge = await _engine_turn_bridge(world)
    calling = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "kept"}))
    await poll_until(lambda: _began(probe_tools))
    calling.cancel()
    with pytest.raises(asyncio.CancelledError):
        await calling
    await asyncio.sleep(0.1)
    assert probe_tools.waits_cancelled == []
    probe_tools.released.set()
    (result,) = await world.until_event(session_id, "bridge.result")
    assert (result.data["call_id"], result.data["ok"], result.data["result"]) == ("c-1", True, "kept")
    store = get_run_index_store()

    async def entered() -> bool:
        row = await store.get(turn_run_id(session_id, 1))
        return row is not None and len(row.calls) == 1

    await poll_until(entered)
    again = await bridge.call("c-1", _WAIT, {"note": "kept"})
    assert (again.ok, again.result) == (True, "kept")
    assert probe_tools.waits_begun == ["kept"]
    names = await world.event_names(session_id)
    assert (names.count("bridge.call"), names.count("bridge.result")) == (1, 1)
    await holder_lost(session_id)
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended")
    assert [(data["call_id"], data["ok"]) for data in await _bridge_results(world, session_id)] == [("c-1", True)]


async def _began(probe: _ProbeTools) -> bool:
    return bool(probe.waits_begun)


async def test_a_stop_whose_call_end_the_fence_refuses_answers_the_call_lost_and_leaves_its_end_to_the_next_holder(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    passed: list[str] = []

    async def lease_passing_at_the_first_result(
        holder: Holder, write: BridgeEventWriter, event: str, data: dict[str, Any]
    ) -> None:
        if event == "bridge.result" and not passed:
            passed.append(holder.held.session_id)
            await taken_by_another_worker(holder.held.session_id)
        await write(event, data)

    bridge_writes_through(monkeypatch, lease_passing_at_the_first_result)
    caplog.set_level(logging.INFO)
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _WAIT, {})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    assert await stop_session(session_id) == {"turn": 1}

    async def answered() -> bool:
        return bool(world.kind.bridge_results)

    await poll_until(answered)
    lost = "call c-1 was lost with its worker"
    assert [(found.ok, found.error) for found in world.kind.bridge_results] == [(False, lost)]
    await world.released(session_id)
    assert await _bridge_results(world, session_id) == []
    assert lease_lost_lines(caplog) == [
        (logging.WARNING, f"session {session_id}: the lease is no longer this holder's; it stops")
    ]
    await _written_lost_by_the_next_holder(world, session_id, _WAIT)


def _refusing_the_result(refusal: Exception) -> BridgeWriteThrough:
    """Bridge writes whose ``bridge.result`` raises ``refusal``."""

    async def refusing(holder: Holder, write: BridgeEventWriter, event: str, data: dict[str, Any]) -> None:
        if event == "bridge.result":
            raise refusal
        await write(event, data)

    return refusing


async def test_an_engine_turn_s_call_in_flight_when_its_hold_ends_on_its_own_failure_ends_with_the_hold(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id, calling = await _a_call_in_flight(world, probe_tools, "engine turn")
    task = _HOLDERS[session_id][1]
    broken, mended = the_commands_stream_breaks(monkeypatch)
    assert await hold_ended(task) is broken
    assert holder_failures(caplog, session_id) == [broken]
    mended()
    await _ended_with_the_hold_and_written_lost_by_the_next_holder(world, probe_tools, session_id, calling)


async def test_a_call_whose_hold_ends_while_its_bridge_call_is_written_is_answered_lost_and_never_dispatched(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    writing, written = holding_the_bridge_call(monkeypatch)
    session_id, bridge = await _engine_turn_bridge(world)
    holder = held_here(session_id)
    assert holder is not None
    calling = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "never"}))
    await asyncio.wait_for(writing.wait(), timeout=WAIT_TIMEOUT_S)
    stopping = asyncio.create_task(stop_holders())
    await poll_until(bridge_call_ended(holder, "c-1", "lost"))
    written.set()
    await stopping
    result = await asyncio.wait_for(calling, WAIT_TIMEOUT_S)
    assert (result.ok, result.error) == (False, "call c-1 was lost with its worker")
    assert probe_tools.waits_begun == []
    assert holder.held.bridge_calls == {}
    names = await world.event_names(session_id)
    assert "bridge.call" not in names
    assert "bridge.result" not in names


async def test_a_call_presented_again_while_in_flight_joins_it_and_runs_once(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id, bridge = await _engine_turn_bridge(world)
    first = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "once"}))
    again = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "once"}))
    await poll_until(lambda: _began(probe_tools))
    probe_tools.released.set()
    results = await asyncio.wait_for(asyncio.gather(first, again), WAIT_TIMEOUT_S)
    assert [(result.ok, result.result) for result in results] == [(True, "once"), (True, "once")]
    assert probe_tools.waits_begun == ["once"]
    names = await world.event_names(session_id)
    assert (names.count("bridge.call"), names.count("bridge.result")) == (1, 1)


@pytest.mark.parametrize("awaited", [True, False], ids=["awaited", "its caller gone"])
async def test_a_call_whose_end_the_log_refuses_ends_the_hold_on_that_failure(
    world: SessionWorld,
    probe_tools: _ProbeTools,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    awaited: bool,
) -> None:
    refused = RuntimeError("the log refused the result")
    bridge_writes_through(monkeypatch, _refusing_the_result(refused))
    session_id, bridge = await _engine_turn_bridge(world)
    task = _HOLDERS[session_id][1]
    calling = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "refused"}))
    await poll_until(lambda: _began(probe_tools))
    if not awaited:
        calling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await calling
    probe_tools.released.set()
    assert await hold_ended(task) is refused
    assert holder_failures(caplog, session_id) == [refused]
    if awaited:
        with pytest.raises(RuntimeError, match="the log refused the result"):
            await calling


async def test_a_hold_whose_turn_ended_does_not_release_while_a_call_its_caller_stopped_waiting_for_runs(
    world: SessionWorld, probe_tools: _ProbeTools
) -> None:
    session_id = await world.opened()
    world.kind.bridge_wait = 0.2
    world.kind.bridge_calls = [("c-1", _WAIT, {"note": "outlives its turn"})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "turn.ended")
    assert world.kind.bridge_waits_ended == ["c-1"]
    await asyncio.sleep(0.5)
    assert held_here(session_id) is not None
    assert await _bridge_results(world, session_id) == []
    probe_tools.released.set()
    (result,) = await world.until_event(session_id, "bridge.result")
    assert (result.data["ok"], result.data["result"]) == (True, "outlives its turn")
    await world.released(session_id)


async def test_a_turn_s_stop_leaves_an_open_work_s_call_running(world: SessionWorld, probe_tools: _ProbeTools) -> None:
    session_id, calling = await _a_call_in_flight(world, probe_tools, "open work")
    world.kind.start_work = None
    await world.turn_held(session_id, "second", turn=2)
    assert await stop_session(session_id) == {"turn": 2}
    await world.until_event(session_id, "turn.ended", count=2)
    assert probe_tools.waits_cancelled == []
    assert await _bridge_results(world, session_id) == []
    probe_tools.released.set()
    result = await asyncio.wait_for(calling, WAIT_TIMEOUT_S)
    assert (result.ok, result.result) == (True, "in flight")
    (logged,) = await world.until_event(session_id, "bridge.result")
    assert (logged.data["call_id"], logged.data["ok"]) == ("c-1", True)


async def test_a_call_presented_again_while_its_first_writes_its_end_joins_it_and_runs_once(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    ending, go = holding_the_bridge_event(monkeypatch, "bridge.result")
    reads: list[str] = []
    read_taken = asyncio.Event()
    logged_bridge_result = turns.logged_bridge_result

    async def a_later_read_answered_once_the_first_call_left(holder: Holder, call_id: str) -> BridgeCallResult | None:
        reads.append(call_id)
        result = await logged_bridge_result(holder, call_id)
        if len(reads) > 1:
            # The read's statement ran before the first call's end committed; its answer arrives after the call left.
            read_taken.set()

            async def left() -> bool:
                return call_id not in holder.held.bridge_calls

            await poll_until(left)
        return result

    monkeypatch.setattr(turns, "logged_bridge_result", a_later_read_answered_once_the_first_call_left)
    session_id, bridge = await _engine_turn_bridge(world)
    first = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "once"}))
    await poll_until(lambda: _began(probe_tools))
    probe_tools.released.set()
    await asyncio.wait_for(ending.wait(), WAIT_TIMEOUT_S)
    again = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "once"}))
    await asyncio.sleep(0)
    if len(reads) > 1:
        await asyncio.wait_for(read_taken.wait(), WAIT_TIMEOUT_S)
    go.set()
    results = await asyncio.wait_for(asyncio.gather(first, again), WAIT_TIMEOUT_S)
    assert [(result.ok, result.result) for result in results] == [(True, "once"), (True, "once")]
    assert probe_tools.waits_begun == ["once"]
    names = await world.event_names(session_id)
    assert (names.count("bridge.call"), names.count("bridge.result")) == (1, 1)
    row = await turn_row(session_id, 1)
    assert [entry["call_id"] for entry in row.calls] == ["c-1"]


async def test_a_call_whose_bind_raises_ends_the_hold_on_it_and_is_written_lost_by_the_next_holder(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    failure = RuntimeError("the identity store is unreachable")
    session_id, bridge = await _engine_turn_bridge(world)
    task = _HOLDERS[session_id][1]
    turn_bind = turns.turn_bind

    async def bind_raising(holder: Holder, number: int) -> Any:
        raise failure

    monkeypatch.setattr(turns, "turn_bind", bind_raising)
    with pytest.raises(RuntimeError, match="the identity store is unreachable"):
        await bridge.call("c-1", _ECHO, {"payload": "never"})
    assert await hold_ended(task) is failure
    assert holder_failures(caplog, session_id) == [failure]
    monkeypatch.setattr(turns, "turn_bind", turn_bind)
    await _written_lost_by_the_next_holder(world, session_id, _ECHO)


@asynccontextmanager
async def _turn_row_held(session_id: str, turn: int) -> AsyncIterator[None]:
    """Hold the row of turn ``turn`` locked from a transaction of the test's own: a write of it waits until the block
    exits."""
    async with skeleton_transaction() as conn:
        await conn.execute("SELECT 1 FROM run_index WHERE run_id = %s FOR UPDATE", (turn_run_id(session_id, turn),))
        yield


def _entries_refused(monkeypatch: pytest.MonkeyPatch, run_id: str, refusal: Exception) -> None:
    """Have the run index refuse the first ``calls`` entry, or terminal, written to row ``run_id`` from now on."""
    refuse = run_store_module._refuse_missing_run
    refused: list[str] = []

    def refusing_once(cur: Any, refused_id: str) -> None:
        if refused_id == run_id and not refused:
            refused.append(refused_id)
            raise refusal
        refuse(cur, refused_id)

    monkeypatch.setattr(run_store_module, "_refuse_missing_run", refusing_once)


async def _calls_on_row(session_id: str, turn: int) -> list[tuple[str, Any]]:
    """Each entry on turn ``turn``'s row as its id and its error, or its result."""
    row = await turn_row(session_id, turn)
    return [(entry["call_id"], entry.get("error", entry.get("result"))) for entry in row.calls]


async def _ended_past_the_bound(world: SessionWorld, task: asyncio.Task[None]) -> asyncio.Task[None]:
    """The worker's stop, running until it has ended ``task`` outright past its bound."""
    stopping = asyncio.create_task(stop_holders())

    async def cancelled() -> bool:
        return task.cancelling() > 0

    await poll_until(cancelled)
    return stopping


async def test_a_holder_ended_past_the_bound_while_its_turn_s_stop_waits_lets_the_stopped_call_write_its_end_whole(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id, bridge = await _engine_turn_bridge(world)
    holder, task = _HOLDERS[session_id]
    async with _turn_row_held(session_id, 1):
        calling = asyncio.create_task(bridge.call("c-1", _WAIT, {"note": "stopped"}))
        await poll_until(lambda: _began(probe_tools))
        assert await stop_session(session_id) == {"turn": 1}
        await poll_until(a_statement_waits_on_a_lock)
        call_task = holder.held.bridge_calls["c-1"].task
        stopping = await _ended_past_the_bound(world, task)
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    assert task.cancelled()
    assert call_task.done()
    assert not call_task.cancelled()
    stopped = "call c-1 was stopped"
    result = await asyncio.wait_for(calling, WAIT_TIMEOUT_S)
    assert (result.ok, result.error) == (False, stopped)
    assert "interrupt" not in world.kind.calls
    assert holder.held.bridge_calls == {}
    assert await _bridge_results(world, session_id) == [
        {"call_id": "c-1", "name": _WAIT, "ok": False, "error": stopped}
    ]
    row = await turn_row(session_id, 1)
    assert [(entry["call_id"], entry["error"]) for entry in row.calls] == [("c-1", stopped)]


async def test_a_holder_ended_past_the_bound_while_its_hold_s_end_waits_lets_a_call_in_its_end_write_it_whole(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id, bridge = await _engine_turn_bridge(world)
    holder, task = _HOLDERS[session_id]
    dispatching = asyncio.create_task(bridge.call("c-2", _WAIT, {"note": "lost"}))
    await poll_until(lambda: _began(probe_tools))
    dispatching_task = holder.held.bridge_calls["c-2"].task
    async with _turn_row_held(session_id, 1):
        ending = asyncio.create_task(bridge.call("c-1", _ECHO, {"payload": "whole"}))
        await poll_until(a_statement_waits_on_a_lock)
        ending_task = holder.held.bridge_calls["c-1"].task
        stopping = await _ended_past_the_bound(world, task)
        assert not ending_task.done()
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    assert task.cancelled()
    assert ending_task.done()
    assert dispatching_task.done()
    assert holder.held.bridge_calls == {}
    whole = await ending
    assert (whole.ok, whole.result) == (True, "whole")
    lost = await dispatching
    assert (lost.ok, lost.error) == (False, "call c-2 was lost with its worker")
    assert probe_tools.waits_cancelled == ["lost"]
    assert [(data["call_id"], data["ok"]) for data in await _bridge_results(world, session_id)] == [("c-1", True)]
    row = await turn_row(session_id, 1)
    assert [(entry["call_id"], entry["result"]) for entry in row.calls] == [("c-1", "whole")]


async def test_a_take_over_ended_past_the_bound_in_a_lost_call_s_end_writes_none_of_it_for_the_next_holder_to_write(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    session_id, calling = await _a_call_in_flight(world, probe_tools, "engine turn")
    await stop_holders()
    lost = "call c-1 was lost with its worker"
    assert (await asyncio.wait_for(calling, WAIT_TIMEOUT_S)).error == lost
    await lease_lapsed(session_id)
    async with _turn_row_held(session_id, 1):
        assert await hold_and_serve(session_id) is not None
        task = _HOLDERS[session_id][1]
        await poll_until(a_statement_waits_on_a_lock)
        stopping = await _ended_past_the_bound(world, task)
        await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    assert task.cancelled()
    assert await _bridge_results(world, session_id) == []
    assert await _calls_on_row(session_id, 1) == []
    await _written_lost_by_the_next_holder(world, session_id, _WAIT)


async def test_a_call_whose_entry_the_run_index_refuses_writes_none_of_its_end_and_is_written_lost_by_the_next_holder(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    session_id, bridge = await _engine_turn_bridge(world)
    task = _HOLDERS[session_id][1]
    refused = RuntimeError("the run index refused the entry")
    _entries_refused(monkeypatch, turn_run_id(session_id, 1), refused)
    with pytest.raises(RuntimeError, match="the run index refused the entry"):
        await bridge.call("c-1", _ECHO, {"payload": "refused"})
    assert await hold_ended(task) is refused
    assert holder_failures(caplog, session_id) == [refused]
    names = await world.event_names(session_id)
    assert "bridge.call" in names
    assert "bridge.result" not in names
    assert await _calls_on_row(session_id, 1) == []
    await _written_lost_by_the_next_holder(world, session_id, _ECHO)


async def test_a_holder_ended_past_the_bound_whose_call_s_end_then_fails_logs_that_failure_and_writes_none_of_the_end(
    world: SessionWorld, probe_tools: _ProbeTools, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "0.5")
    reset_all_settings()
    caplog.set_level(logging.WARNING)
    session_id, bridge = await _engine_turn_bridge(world)
    holder, task = _HOLDERS[session_id]
    refused = RuntimeError("the run index refused the entry")
    async with _turn_row_held(session_id, 1):
        ending = asyncio.create_task(bridge.call("c-1", _ECHO, {"payload": "refused"}))
        await poll_until(a_statement_waits_on_a_lock)
        _entries_refused(monkeypatch, turn_run_id(session_id, 1), refused)
        stuck = the_drain_s_next_read_sticks(monkeypatch)
        holder.poke()
        await asyncio.wait_for(stuck.wait(), WAIT_TIMEOUT_S)
        stopping = await _ended_past_the_bound(world, task)
        await world.until_hold_ended(holder)
        assert not task.done()
    await asyncio.wait_for(stopping, WAIT_TIMEOUT_S)
    assert task.cancelled()
    (logged,) = cancelled_while_ending(caplog, session_id)
    assert logged.exc_info is not None
    assert logged.exc_info[1] is refused
    with pytest.raises(RuntimeError, match="the run index refused the entry"):
        await ending
    assert await _bridge_results(world, session_id) == []
    assert await _calls_on_row(session_id, 1) == []
    await _written_lost_by_the_next_holder(world, session_id, _ECHO)
