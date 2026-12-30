"""A turn a lost holder opened and the next one ends: its row's connections and its length are those of its start."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tai42_skeleton.runs import store as store_module
from tai42_skeleton.runs.models import RunRow
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sessions.actor import engine_turns, turn_end, turns
from tai42_skeleton.sessions.actor.held import HeldSession, Hold, RunningTurn
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.turn_rows import turn_run_id
from tai42_skeleton.sessions.writes import SessionWrite

from .._fakes.client_ctx import serve_fake_postgres
from ..runs.conftest import FakeRunIndexPg
from .conftest import held_session

_USED = [{"connection_id": "conn-1", "shared": True}]
_RECORD = SimpleNamespace(owner="usr-alice", key=None, reply_to=None, origin=None, state="running", open_work={})
_LENGTH = timedelta(hours=1)


class _Write:
    """A fenced write whose runs-index statements run on the fake rows; it keeps the events appended."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def append(self, session_id: str, turn: int, event: str, data: dict[str, Any]) -> None:
        self.events.append((event, data))

    async def done(self, command_id: int) -> None:
        return None


def _answering(value: Any) -> Callable[..., Awaitable[Any]]:
    async def answer(*args: Any, **kwargs: Any) -> Any:
        return value

    return answer


@pytest.fixture
def write(monkeypatch: pytest.MonkeyPatch) -> _Write:
    """The write every fenced write of a session is, over an empty runs index."""
    pg = FakeRunIndexPg()
    serve_fake_postgres(monkeypatch, store_module, pg)
    fenced_write = _Write(pg.connection().cursor())

    @asynccontextmanager
    async def fenced(held: HeldSession) -> AsyncIterator[_Write]:
        yield fenced_write

    monkeypatch.setattr(HeldSession, "fenced", fenced)
    monkeypatch.setattr(HeldSession, "reread", _answering(_RECORD))
    monkeypatch.setattr(turn_end, "withdraw_turn_asks", _answering(None))
    monkeypatch.setattr(turn_end, "turn_runs_or_waits", lambda record: False)
    for taking_over in (turns, engine_turns):
        monkeypatch.setattr(taking_over, "logged_failure", _answering(None))
        monkeypatch.setattr(taking_over, "resend_resumed_finals", _answering(None))
    monkeypatch.setattr(engine_turns, "origin_address", lambda record: None)
    return fenced_write


async def _opened_by_a_lost_holder(write: _Write, *, door: str, input_id: str | None) -> None:
    lost = held_session(Hold("t-1"), record=_RECORD)
    lost.credential_record = list(_USED)
    turn = RunningTurn(
        number=3,
        command_id=11,
        input_id=input_id,
        door=door,
        principal="usr-alice",
        key=None,
        run_id=turn_run_id("s-1", 3),
        started_at=datetime.now(UTC) - _LENGTH,
        address=None,
    )
    await turns.open_turn_row(lost, cast(SessionWrite, write), turn)


async def _take_over_an_input_s_turn(holder: Holder, monkeypatch: pytest.MonkeyPatch) -> None:
    row = InputRecord("in-1", "s-1", datetime.now(UTC), "look", [], "api", None, None, 3)
    monkeypatch.setattr(turns, "input_of_turn", _answering(row))
    monkeypatch.setattr(turns, "_taken_command_of", _answering(11))
    await turns.hold_input_turn(holder, 3)


async def _take_over_an_engine_s_turn(holder: Holder, monkeypatch: pytest.MonkeyPatch) -> None:
    command = SimpleNamespace(id=11, payload={"frame_id": "fe1", "origin": {"kind": "timer"}})
    monkeypatch.setattr(engine_turns, "pending_engine_turns", _answering([command]))
    await engine_turns.resume_engine_turn(holder, 3, "fe1")


type _TakeOver = Callable[[Holder, pytest.MonkeyPatch], Awaitable[None]]

_every_take_over = pytest.mark.parametrize(
    ("take_over", "door", "input_id"),
    [(_take_over_an_input_s_turn, "api", "in-1"), (_take_over_an_engine_s_turn, "engine", None)],
    ids=["an input's turn", "an engine's turn"],
)


async def _ended_by_the_next_holder(take_over: _TakeOver, monkeypatch: pytest.MonkeyPatch) -> None:
    holder = Holder(held_session(Hold("t-2"), record=_RECORD), continued=True)
    await take_over(holder, monkeypatch)
    turn = holder.held.turn
    assert turn is not None
    await turns.end_turn(holder, turn, usage=None)


async def _row() -> RunRow:
    row = await get_run_index_store().get(turn_run_id("s-1", 3))
    assert row is not None
    return row


@_every_take_over
async def test_a_turn_taken_over_ends_with_its_whole_length(
    write: _Write, monkeypatch: pytest.MonkeyPatch, take_over: _TakeOver, door: str, input_id: str | None
) -> None:
    await _opened_by_a_lost_holder(write, door=door, input_id=input_id)
    await _ended_by_the_next_holder(take_over, monkeypatch)
    [(event, data)] = write.events
    assert event == "turn.ended"
    assert timedelta(milliseconds=data["duration_ms"]) >= _LENGTH


@_every_take_over
async def test_a_turn_taken_over_keeps_the_connections_its_row_was_opened_with(
    write: _Write, monkeypatch: pytest.MonkeyPatch, take_over: _TakeOver, door: str, input_id: str | None
) -> None:
    await _opened_by_a_lost_holder(write, door=door, input_id=input_id)
    opened = await _row()
    await _ended_by_the_next_holder(take_over, monkeypatch)
    ended = await _row()
    assert (opened.outcome, opened.connections) == ("running", _USED)
    assert (ended.outcome, ended.connections) == ("success", _USED)
