"""A turn's row on a REAL Postgres and Redis: opened with its ``turn.started``, at both doors a turn starts through.

A holder lost while a turn opens leaves the log and the runs index agreeing: no ``turn.started`` without its row,
no row without its ``turn.started``.

OPT-IN (the harness in ``conftest.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import EngineOrigin

from tai42_skeleton.operations.sessions import get_session
from tai42_skeleton.runs.models import RunIndexFilter, RunRow, RunScope
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor import turns
from tai42_skeleton.sessions.actor.turns import turn_run_id
from tai42_skeleton.sessions.actor.workers import hold_and_serve, stop_holders
from tai42_skeleton.sessions.store import sessions_transaction

from .conftest import SessionWorld

pytestmark = pytest.mark.integration

_ORIGIN = EngineOrigin(kind="scheduled-wakeup")

# The runs index's writes of a start row: pooled, and in the caller's transaction.
_START_ROW_WRITES = ("insert_start", "insert_start_in")


class _HeldStartRow:
    """The runs index with its first start-row write held, never released; every other call passes through."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self.entered = asyncio.Event()

    def __getattr__(self, name: str) -> Any:
        operation = getattr(self._store, name)
        if name not in _START_ROW_WRITES:
            return operation

        async def held(*args: Any, **kwargs: Any) -> Any:
            if not self.entered.is_set():
                self.entered.set()
                await asyncio.Event().wait()
            return await operation(*args, **kwargs)

        return held


@pytest.fixture
def held_start_row(monkeypatch: pytest.MonkeyPatch) -> _HeldStartRow:
    held = _HeldStartRow(get_run_index_store())
    monkeypatch.setattr(turns, "get_run_index_store", lambda: held)
    return held


async def _lost_inside_the_start_row(world: SessionWorld, held: _HeldStartRow, session_id: str) -> None:
    """The holder lost while the turn's start row is being written; its lease lapsed."""

    async def entered() -> bool:
        return held.entered.is_set()

    await world.until(entered)
    await stop_holders()
    async with sessions_transaction() as conn:
        await conn.execute("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = %s", (session_id,))


async def _cancelled(call: asyncio.Task[Any]) -> None:
    call.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await call


async def _turn_rows(session_id: str) -> list[RunRow]:
    scoped = await get_run_index_store().list(RunScope(every_row=True), RunIndexFilter(session=session_id), limit=100)
    return [entry.row for entry in scoped]


async def _started_turns(world: SessionWorld, session_id: str) -> list[int]:
    return [event.turn for event in await world.events(session_id) if event.event == "turn.started"]


async def test_a_holder_lost_while_an_input_s_turn_opens_leaves_no_turn_without_its_row(
    world: SessionWorld, held_start_row: _HeldStartRow
) -> None:
    session_id = await world.opened()
    sending: asyncio.Task[Any] = asyncio.create_task(world.send(session_id, "first"))
    await _lost_inside_the_start_row(world, held_start_row, session_id)
    await _cancelled(sending)
    assert await hold_and_serve(session_id) is not None
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    assert await _started_turns(world, session_id) == [1]
    row = await get_run_index_store().get(turn_run_id(session_id, 1))
    assert row is not None
    assert (row.kind, row.session_id, row.turn, row.outcome) == ("turn", session_id, 1, "success")
    assert [row.turn for row in await _turn_rows(session_id)] == [1]
    assert (await get_session(session_id))["usage"]["turns"] == 1
    assert world.kind.calls.count("turn first") == 1


async def test_a_holder_lost_while_an_engine_turn_opens_leaves_no_turn_without_its_row(
    world: SessionWorld, held_start_row: _HeldStartRow
) -> None:
    session_id = await world.opened(keep_running=True)
    runtime = world.kind.runtime
    assert runtime is not None
    opening: asyncio.Task[Any] = asyncio.create_task(runtime.open_turn(_ORIGIN, "fe1"))
    await _lost_inside_the_start_row(world, held_start_row, session_id)
    with pytest.raises(ToolError, match=r"^engine ended before the turn opened$"):
        await opening
    assert await hold_and_serve(session_id) is not None

    async def refused() -> bool:
        return any(event.event == "error" for event in await world.events(session_id))

    await world.until(refused)
    assert await _started_turns(world, session_id) == []
    assert await _turn_rows(session_id) == []
    (error,) = [event for event in await world.events(session_id) if event.event == "error"]
    assert error.data == {"code": "engine_turn_refused", "message": "engine turn fe1 was lost with its worker"}
