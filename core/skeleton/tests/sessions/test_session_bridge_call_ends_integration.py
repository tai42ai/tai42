"""A bridge call's end on a REAL Postgres and Redis: its entry on its turn's row for every end a call has.

The dispatch's, the stop's and the take-over's end each write the call's ``bridge.result`` and append its entry to
the ``calls`` of the row of the turn it acts for; a turn the take-over ends ``worker lost`` gets its row's terminal.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState, SessionRuntime
from tai42_contract.app import tai42_app
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.runs.models import RunRow
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor.turns import turn_run_id
from tai42_skeleton.sessions.actor.workers import held_here, hold_and_serve, stop_holders
from tai42_skeleton.sessions.store import read_record, sessions_transaction

from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_WAIT = "bridge_probe_wait"
_ECHO = "bridge_probe_echo"


@pytest.fixture
async def probe_tools(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[asyncio.Event]:
    """Two tools in every session's reach: one waiting on the returned event, one echoing its payload."""
    released = asyncio.Event()

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_wait(note: str = "") -> str:
        """Wait until the test releases it."""
        await released.wait()
        return note

    @tai42_app.tools.tool(force=True)
    async def bridge_probe_echo(payload: str) -> str:
        """Answer the payload."""
        return payload

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["bridge_probe_*"]')
    reset_all_settings()
    try:
        yield released
    finally:
        released.set()
        tai42_app.tools.remove_tool(_WAIT)
        tai42_app.tools.remove_tool(_ECHO)


def _digest(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()


async def _ended_row(world: SessionWorld, session_id: str, turn: int) -> RunRow:
    """The row of turn ``turn`` once its terminal is written."""
    store = get_run_index_store()

    async def ended() -> bool:
        row = await store.get(turn_run_id(session_id, turn))
        return row is not None and row.ended_at is not None

    await world.until(ended)
    row = await store.get(turn_run_id(session_id, turn))
    assert row is not None
    return row


async def _holder_lost(session_id: str) -> None:
    await stop_holders()
    async with sessions_transaction() as conn:
        await conn.execute("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = %s", (session_id,))


@pytest.mark.parametrize("compute", ["attached idle", "asleep"])
async def test_a_call_lost_with_its_worker_is_on_the_row_of_its_turn_ended_worker_lost(
    world: SessionWorld, probe_tools: asyncio.Event, compute: str
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _WAIT, {"note": "lost"})]
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.call")
    await _holder_lost(session_id)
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


async def test_a_call_completed_before_the_loss_stays_on_the_row_of_the_turn_taken_up_mid_turn(
    world: SessionWorld, probe_tools: asyncio.Event
) -> None:
    session_id = await world.opened()
    world.kind.bridge_calls = [("c-1", _ECHO, {"payload": "kept"})]
    world.kind.hold_turn.clear()
    await world.send(session_id, "call")
    await world.until_event(session_id, "bridge.result")
    await _holder_lost(session_id)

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
    assert [event.event for event in await world.events(session_id)].count("bridge.result") == 1


async def test_a_call_of_open_work_after_its_turn_ended_is_on_that_turn_s_row(
    world: SessionWorld, probe_tools: asyncio.Event
) -> None:
    session_id = await world.opened()
    world.kind.start_work = "w1"
    await world.send(session_id, "work")
    await world.until_event(session_id, "turn.ended")
    assert (await _ended_row(world, session_id, 1)).calls == []
    assert world.kind.runtime is not None
    result = await world.kind.runtime.work("w1").bridge.call("c-w", _ECHO, {"payload": "later"})
    assert (result.ok, result.result) == (True, "later")
    row = await _ended_row(world, session_id, 1)
    (entry,) = row.calls
    assert (entry["call_id"], entry["name"], entry["ok"], entry["result"]) == ("c-w", _ECHO, True, "later")


async def test_a_call_in_flight_when_its_turn_is_stopped_is_on_the_row_stopped(
    world: SessionWorld, probe_tools: asyncio.Event
) -> None:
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


async def test_a_call_in_flight_when_its_holder_stops_ends_with_its_turn_and_is_never_read_as_stopped(
    world: SessionWorld, probe_tools: asyncio.Event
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
    await asyncio.gather(turn_task, return_exceptions=True)
    assert turn_task.cancelled()
    assert world.kind.bridge_results == []
    names = [event.event for event in await world.events(session_id)]
    assert "bridge.result" not in names
    assert "turn.ended" not in names
