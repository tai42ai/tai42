"""A question whose raise is still drafted as its turn or its open work ends is refused: not logged, not shown.

The holder, the raise, the stop and the ends are the platform's own; the store, the machinery and the draft are doubles.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.agent_kinds import BackgroundFinishedEvent, RuntimeRefused, WorkFinished
from tai42_contract.interactions.models.formats import AnswerFormat
from tai42_contract.tools import RetryLevel
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, wait_reached

from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.sessions.act_refusals import ActRefusedError
from tai42_skeleton.sessions.actor import ask_ends, asks, turn_end, turns
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor.held import Hold, RunningTurn, TurnBind
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.turn_stop import stop_turn
from tai42_skeleton.sessions.log import LoggedEvent

from ._scripted_kind import ScriptedKind
from .conftest import held_session, running_turn

_ENDS = {"ask.answered", "ask.expired", "ask.withdrawn"}


@dataclass
class _Session:
    """One session's log, record and commands, what its person was shown, and the draft of its ask while held."""

    log: list[LoggedEvent] = field(default_factory=list)
    shown: list[str] = field(default_factory=list)
    drafting: asyncio.Event = field(default_factory=asyncio.Event)
    draft_goes_on: asyncio.Event = field(default_factory=asyncio.Event)
    record: SimpleNamespace = field(
        default_factory=lambda: SimpleNamespace(
            id="s-1", state="running", open_work={"w-1": 1}, key=None, owner="usr-alice", origin=None
        )
    )

    def events(self) -> list[tuple[str, int]]:
        return [(logged.event, logged.turn) for logged in self.log]

    def end_of(self, asked: LoggedEvent) -> LoggedEvent | None:
        return next((e for e in self.log if e.event in _ENDS and e.data["ask_id"] == asked.data["ask_id"]), None)


class _Write:
    """A fenced write of the session's doubles."""

    conn = object()

    def __init__(self, session: _Session) -> None:
        self._session = session

    async def record(self, session_id: str) -> SimpleNamespace:
        return SimpleNamespace(**vars(self._session.record))

    async def now(self) -> datetime:
        return datetime.now(UTC)

    async def append(
        self,
        session_id: str,
        turn: int,
        event: str,
        data: dict[str, Any],
        frame_id: str | None = None,
        *,
        work_id: str | None = None,
        publish: bool = True,
    ) -> LoggedEvent:
        seq = len(self._session.log) + 1
        logged = LoggedEvent(session_id, seq, turn, datetime.now(UTC), event, data, frame_id, work_id)
        self._session.log.append(logged)
        return logged

    async def set(self, session_id: str, **fields: Any) -> None:
        vars(self._session.record).update(fields)

    async def write_command(self, session_id: str, kind: str, payload: dict[str, Any]) -> int:
        return 1

    async def done(self, command_id: int) -> None:
        return None


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> _Session:
    """The session whose store, machinery and draft stand in for the platform's."""
    session = _Session()

    @asynccontextmanager
    async def fenced_write(token: str, ids: tuple[str, ...]) -> AsyncIterator[_Write]:
        await asyncio.sleep(0)
        yield _Write(session)

    async def read_record(session_id: str) -> SimpleNamespace:
        return SimpleNamespace(**vars(session.record))

    async def ask_ended(asked: LoggedEvent, *, conn: Any = None) -> LoggedEvent | None:
        return session.end_of(asked)

    async def pending(session_id: str, turn: int, *, conn: Any) -> list[LoggedEvent]:
        return [e for e in session.log if e.event == "ask" and e.turn == turn and session.end_of(e) is None]

    async def identity(record: Any) -> SimpleNamespace:
        return SimpleNamespace(user_id="usr-alice", key_fingerprint="")

    async def no_input(session_id: str, turn: int) -> None:
        return None

    async def deliver(prepared: Any, session_id: str) -> None:
        session.shown.append(prepared.ask_id)

    async def publish(session_id: str, logged: list[LoggedEvent]) -> None:
        return None

    async def draft_ask(place: Any, shape: AskShape, **arguments: Any) -> SimpleNamespace:
        session.drafting.set()
        await park_until(session.draft_goes_on)

        async def persist() -> SimpleNamespace:
            return SimpleNamespace(ask_id="ask-1")

        return SimpleNamespace(
            interaction_id="ask-1",
            shape=shape,
            validation=SimpleNamespace(fmt="text"),
            format_payload=None,
            window=SimpleNamespace(budget=60),
            persist=persist,
        )

    class _Index:
        async def update_outcome_in(self, *args: Any, **kwargs: Any) -> None:
            return None

    monkeypatch.setattr(held_module, "fenced_write", fenced_write)
    monkeypatch.setattr(held_module, "read_held_record", read_record)
    monkeypatch.setattr(asks, "ask_ended", ask_ended)
    monkeypatch.setattr(ask_ends, "ask_ended", ask_ended)
    monkeypatch.setattr(ask_ends, "pending_turn_asks", pending)
    monkeypatch.setattr(asks, "bound_session_identity", identity)
    monkeypatch.setattr(asks, "input_of_turn", no_input)
    monkeypatch.setattr(asks, "draft_session_ask", draft_ask)
    monkeypatch.setattr(asks, "publish_committed", publish)
    monkeypatch.setattr(asks, "deliver_session_ask", deliver)
    monkeypatch.setattr(turn_end, "get_run_index_store", _Index)
    return session


def _turn(number: int, input_id: str | None) -> RunningTurn:
    turn = running_turn(input_id=input_id, door="api:sessions")
    turn.number = turn.command_id = number
    return turn


def _holder(session: _Session, *, input_id: str | None = "in-1") -> Holder:
    """The holder of ``session`` whose turn 1 runs: an input's, or the engine's own where ``input_id`` is ``None``."""
    held = held_session(Hold("t-1"), kind=ScriptedKind("scripted"), record=SimpleNamespace(**vars(session.record)))
    held.turn = _turn(1, input_id)
    held.turn_binds[1] = TurnBind(
        door="api:sessions", identity=DEPLOYMENT_IDENTITY, reach=[], retry=RetryLevel.NEVER_REACHED
    )
    return Holder(held)


def _kind_asks(runtime: Any) -> Awaitable[str]:
    return runtime.ask("go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-1")


async def _end_turn(holder: Holder) -> None:
    turn = holder.held.turn
    assert turn is not None
    await turns.end_turn(holder, turn, usage=None)


async def _stop_and_end_turn(holder: Holder) -> None:
    turn = holder.held.turn
    assert turn is not None
    await stop_turn(holder, turn)
    await _end_turn(holder)


async def _next_turn_runs(holder: Holder) -> None:
    await _end_turn(holder)
    holder.held.turn = _turn(2, "in-2")


async def _raised_beside(session: _Session, raising: Awaitable[Any], end: Awaitable[None]) -> Any:
    """What ``raising`` gives, its draft held while ``end`` runs."""
    raised = asyncio.ensure_future(raising)
    await wait_reached(session.drafting, "the ask's draft")
    await end
    session.draft_goes_on.set()
    return await asyncio.wait_for(raised, WAIT_TIMEOUT_S)


@pytest.mark.parametrize(
    ("input_id", "end"),
    [("in-1", _end_turn), (None, _end_turn), ("in-1", _stop_and_end_turn), ("in-1", _next_turn_runs)],
    ids=["an input's turn", "an engine's own turn", "a stopped turn", "the next turn runs"],
)
async def test_a_question_still_drafted_as_its_turn_ends_is_refused_and_never_shown(
    session: _Session, input_id: str | None, end: Callable[[Holder], Awaitable[None]]
) -> None:
    holder = _holder(session, input_id=input_id)
    with pytest.raises(RuntimeRefused, match=r"^turn 1 ended$"):
        await _raised_beside(session, _kind_asks(holder.runtime), end(holder))
    assert (session.events(), session.shown) == ([("turn.ended", 1)], [])
    assert session.record.state == "idle"
    assert not holder.held.hold.ended


async def test_a_bridge_call_s_question_still_drafted_as_its_turn_ends_is_refused_and_waits_for_nothing(
    session: _Session,
) -> None:
    holder = _holder(session)
    asker = asks.CallAsker(holder=holder, turn=1, work_id=None, call_id="c-1")
    raising = asker.ask(AskShape(question="go on?"), answer_format="text", schema=None, verifier=None, expiry_at=None)
    with pytest.raises(ActRefusedError, match=r"^turn 1 ended$"):
        await _raised_beside(session, raising, _end_turn(holder))
    assert (session.events(), session.shown, holder.held.ask_waiters) == ([("turn.ended", 1)], [], {})


async def test_a_question_still_drafted_as_its_open_work_ends_is_refused_and_never_shown(session: _Session) -> None:
    holder = _holder(session)
    work = holder.runtime.work("w-1")
    finished = BackgroundFinishedEvent(frame_id="f-2", data=WorkFinished(work_id="w-1", ok=True, result="done"))
    with pytest.raises(RuntimeRefused, match=r"^work w-1 is not open$"):
        await _raised_beside(session, _kind_asks(work), work.emit(finished))
    assert (session.events(), session.shown) == ([("background.finished", 1)], [])


async def test_a_question_of_open_work_is_logged_and_shown_after_the_turn_that_started_the_work(
    session: _Session,
) -> None:
    holder = _holder(session)
    asked = await _raised_beside(session, _kind_asks(holder.runtime.work("w-1")), _end_turn(holder))
    assert (asked, session.shown) == ("ask-1", ["ask-1"])
    assert session.events() == [("turn.ended", 1), ("ask", 1)]


async def test_a_question_logged_before_its_turn_s_end_is_withdrawn_by_that_end(session: _Session) -> None:
    holder = _holder(session)
    session.draft_goes_on.set()
    assert await _kind_asks(holder.runtime) == "ask-1"
    await _end_turn(holder)
    assert session.events() == [("ask", 1), ("ask.withdrawn", 1), ("turn.ended", 1)]
