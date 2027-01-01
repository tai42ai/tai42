"""A session ask's end is read off who resolved it, never off the value; a bridge call's ask returns or raises it; a
withdrawal's close hands the waiting call its withdrawal, then closes the ask in the machinery where it holds it; an
expiry that kills stops its turn only while the turn's events run; a
take-over withdraws an unheld ask only where nothing ended it and no ``answer`` command awaits it; an ask of the turn
that ended while the turn goes on lets the working sign of the message the turn answers go on."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskWithdrawn, WithdrawCause
from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue
from tai42_contract.tools import FailureState, failure_state, failure_state_scope

from tai42_skeleton.conversations import working_signal
from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.cancel_response import CANCEL_ANSWERED_BY
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.sessions.actor import ask_ends
from tai42_skeleton.sessions.actor.ask_ends import (
    answer_outcome,
    execute_answer,
    execute_withdraw,
    withdraw_unheld_asks,
    withdraw_work_asks,
)
from tai42_skeleton.sessions.actor.asks import call_answer
from tai42_skeleton.sessions.actor.held import TurnAddress
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.queue import Command

from .conftest import running_turn

_ANSWER = {"answer": "withdrawn", "reply_to": None, "params": None}


def test_the_expiry_provenance_is_the_expiry() -> None:
    assert answer_outcome(_ANSWER, EXPIRY_ANSWERED_BY) == AskExpired()


def test_the_cancel_provenance_is_the_withdrawal_cancelled() -> None:
    assert answer_outcome(_ANSWER, CANCEL_ANSWERED_BY) == AskWithdrawn(cause="cancelled")


@pytest.mark.parametrize("value", ["withdrawn", "__expired__", {"outcome": "expired"}, None])
def test_a_person_s_answer_of_any_value_is_an_answer(value: object) -> None:
    outcome = answer_outcome({"answer": value, "reply_to": None, "params": None}, "alice")
    assert outcome == AskAnswered(answer=AskAnswer(answer=value, reply_to=None, params=None))


def test_a_bridge_call_s_answered_ask_returns_the_answer() -> None:
    answered = AskAnswered(answer=AskAnswer(answer=3, reply_to=None, params=None))
    assert call_answer("a1", answered, 60, sensitive=False) == AskAnswer(answer=3, reply_to=None, params=None)


def test_a_bridge_call_s_sensitive_ask_returns_the_answer_wrapped() -> None:
    answered = AskAnswered(answer=AskAnswer(answer="s3cr3t", reply_to=None, params={"k": "v"}))
    returned = call_answer("a1", answered, 60, sensitive=True)
    assert isinstance(returned.answer, SecretValue)
    assert returned.answer.reveal() == "s3cr3t"
    assert returned.params == {"k": "v"}


def test_a_bridge_call_s_expired_ask_fails_with_the_machinery_s_timeout_text() -> None:
    with pytest.raises(InteractionTimeoutError, match=r"^ask timed out after 60s with no answer \(interaction a1\)$"):
        call_answer("a1", AskExpired(), 60, sensitive=False)


def test_a_bridge_call_s_expired_ask_is_noted_as_a_tool_that_ran() -> None:
    with failure_state_scope():
        with pytest.raises(InteractionTimeoutError):
            call_answer("a1", AskExpired(), 60, sensitive=False)
        assert failure_state() is FailureState.RAN


def test_a_bridge_call_s_withdrawn_ask_fails_with_the_withdrawal() -> None:
    with pytest.raises(ToolError, match=r"^ask a1 was withdrawn \(cancelled\)$"):
        call_answer("a1", AskWithdrawn(cause="cancelled"), 60, sensitive=False)


@dataclass
class _Held:
    """The holder's view of its session a ``withdraw`` reads: its token, its waiters, its fenced writes."""

    acts: list[tuple[Any, ...]] = field(default_factory=list)
    ask_waiters: dict[str, asyncio.Future[Any]] = field(default_factory=dict)
    token: str = "hold-1"

    @asynccontextmanager
    async def fenced(self) -> AsyncIterator[Any]:
        acts = self.acts

        class _Write:
            async def take(self, command_id: int, token: str) -> None:
                acts.append(("take", command_id, token))

            async def done(self, command_id: int) -> None:
                acts.append(("done", command_id))

        yield _Write()


_EXPIRY = datetime(2031, 1, 2, 3, 4, 5, tzinfo=UTC)


def _withdraw(*, taken: bool, cause: str = "work ended") -> Command:
    now = datetime.now(UTC)
    return Command(
        id=7,
        session_id="s1",
        kind="withdraw",
        payload={"ask_id": "a1", "cause": cause, "expiry_at": _EXPIRY.isoformat()},
        written_at=now,
        taken_at=now if taken else None,
        taken_by="lost-hold" if taken else None,
    )


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The machinery closes the ``withdraw`` makes, recorded in order."""
    made: list[tuple[Any, ...]] = []

    async def close(interaction_id: str, cause: str, *, expiry_at: datetime) -> bool:
        made.append(("close", interaction_id, cause, expiry_at))
        return True

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", close)
    return made


@pytest.mark.parametrize("cause", ["work ended", "engine gone"])
async def test_a_withdraw_hands_the_waiting_call_its_withdrawal_then_closes_the_ask(
    closes: list[tuple[Any, ...]], cause: WithdrawCause
) -> None:
    held = _Held(acts=closes)
    waiter: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    held.ask_waiters["a1"] = waiter

    await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=False, cause=cause))

    assert waiter.result() == AskWithdrawn(cause=cause)
    assert held.ask_waiters == {}
    assert closes == [("take", 7, "hold-1"), ("close", "a1", cause, _EXPIRY), ("done", 7)]


async def test_a_withdraw_a_lost_hold_took_is_closed_again_with_no_waiter_to_hand(
    closes: list[tuple[Any, ...]],
) -> None:
    held = _Held(acts=closes)

    await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=True))

    assert closes == [("close", "a1", "work ended", _EXPIRY), ("done", 7)]


async def test_a_close_that_raises_leaves_the_withdraw_not_done(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _Held()

    async def refused(interaction_id: str, cause: str, *, expiry_at: datetime) -> bool:
        raise RuntimeError("the interactions store refused the close")

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", refused)

    with pytest.raises(RuntimeError, match="refused the close"):
        await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=False))
    assert held.acts == [("take", 7, "hold-1")]


@pytest.mark.parametrize("events_ended", [False, True], ids=["events running", "events ended"])
async def test_an_expiry_that_kills_stops_its_turn_only_while_the_turn_s_events_run(
    monkeypatch: pytest.MonkeyPatch, events_ended: bool
) -> None:
    interrupted: list[object] = []
    turn = running_turn(input_id="in-1", door="api:sessions")
    turn.events_ended = events_ended

    async def interrupt(runtime: object) -> None:
        interrupted.append(runtime)

    async def ask_raised(session_id: str, ask_id: str) -> LoggedEvent:
        data = {"ask_id": ask_id, "on_expiry": "kill"}
        return LoggedEvent(session_id="s1", seq=1, turn=turn.number, at=datetime.now(UTC), event="ask", data=data)

    class _AnswerWrite:
        async def done_answer(self, command_id: int) -> None:
            pass

    @asynccontextmanager
    async def fenced() -> AsyncIterator[Any]:
        yield _AnswerWrite()

    monkeypatch.setattr(ask_ends, "ask_raised", ask_raised)
    held = SimpleNamespace(
        session_id="s1", turn=turn, bridge_calls={}, kind=SimpleNamespace(interrupt=interrupt), fenced=fenced
    )
    now = datetime.now(UTC)
    payload = {"ask_id": "a1", "answer": None, "answered_by": EXPIRY_ANSWERED_BY}
    command = Command(3, "s1", "answer", payload, now, now, "lost-hold")

    await execute_answer(cast(Any, SimpleNamespace(held=held, runtime="rt")), command)

    stopped = not events_ended
    assert (turn.stopped, turn.ended_cause) == (stopped, "ask expired" if stopped else None)
    assert interrupted == (["rt"] if stopped else [])


def _asked(ask_id: str) -> LoggedEvent:
    data = {"ask_id": ask_id, "expiry_at": _EXPIRY.isoformat()}
    return LoggedEvent(session_id="s1", seq=1, turn=1, at=datetime.now(UTC), event="ask", data=data)


@dataclass
class _UnheldWrite:
    """The fenced write a take-over's withdrawal writes in, its appends and commands recorded."""

    acts: list[tuple[Any, ...]] = field(default_factory=list)
    conn: object = field(default_factory=object)

    async def append(
        self, session_id: str, turn: int, event: str, data: dict[str, Any], *, work_id: str | None = None
    ) -> None:
        self.acts.append(("append", event, data))

    async def write_command(self, session_id: str, kind: str, payload: dict[str, Any]) -> None:
        self.acts.append(("command", kind, payload))


async def test_a_take_over_withdraws_only_the_unheld_asks_nothing_ended_and_no_answer_awaits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write = _UnheldWrite()
    ended_since = _asked("ended")
    awaited = _asked("awaited")
    lost = _asked("lost")

    async def ask_ended(asked: LoggedEvent, *, conn: Any) -> LoggedEvent | None:
        assert conn is write.conn
        if asked is not ended_since:
            return None
        return LoggedEvent(
            session_id="s1", seq=2, turn=1, at=datetime.now(UTC), event="ask.answered", data={"ask_id": "ended"}
        )

    async def answer_command_written(of: Any, session_id: str, ask_id: str) -> bool:
        assert of is write
        return ask_id == "awaited"

    async def reread(conn_write: Any) -> Any:
        return SimpleNamespace(state="running")

    monkeypatch.setattr(ask_ends, "ask_ended", ask_ended)
    monkeypatch.setattr(ask_ends, "answer_command_written", answer_command_written)
    held = SimpleNamespace(session_id="s1", reread=reread, held_turn=lambda: None)

    await withdraw_unheld_asks(cast(Any, held), cast(Any, write), [ended_since, awaited, lost])

    withdrawn = {"ask_id": "lost", "cause": "worker lost"}
    closing = {**withdrawn, "expiry_at": _EXPIRY.isoformat()}
    assert write.acts == [("append", "ask.withdrawn", withdrawn), ("command", "withdraw", closing)]


class _TakenWrite(_UnheldWrite):
    """The fenced write an ``answer`` command is taken in."""

    async def take(self, command_id: int, token: str) -> None:
        self.acts.append(("take", command_id))

    async def done_answer(self, command_id: int) -> None:
        self.acts.append(("done", command_id))


def _route_turn_held(message_id: str | None, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A held session running its turn 1 on the route's message ``message_id``, no other ask of the turn pending."""
    turn = running_turn(input_id="in-1", door="channel:line")
    turn.address = TurnAddress(route="line", address="alice", inbound_kind="message", message_id=message_id)

    async def reread(write: Any = None) -> Any:
        return SimpleNamespace(state="running")

    async def none_ended(asked: LoggedEvent, *, conn: Any) -> None:
        return None

    async def handed(runtime: object, ask_id: str, outcome: object) -> None:
        return None

    @asynccontextmanager
    async def fenced() -> AsyncIterator[Any]:
        yield _TakenWrite()

    monkeypatch.setattr(ask_ends, "ask_ended", none_ended)
    return SimpleNamespace(
        session_id="s1",
        token="hold-1",
        turn=turn,
        held_turn=lambda: turn,
        reread=reread,
        fenced=fenced,
        kind=SimpleNamespace(answer=handed),
    )


@pytest.fixture
def closed_questions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str | None, str]]:
    """Each question a working sign no longer waits on: the sign's run id and the question."""
    closed: list[tuple[str | None, str]] = []
    monkeypatch.setattr(working_signal, "question_answered", lambda run_id, asked: closed.append((run_id, asked)))
    monkeypatch.setattr(working_signal, "question_withdrawn", lambda run_id, asked: closed.append((run_id, asked)))
    return closed


@pytest.mark.parametrize("answered_by", ["alice", EXPIRY_ANSWERED_BY, CANCEL_ANSWERED_BY])
async def test_the_working_sign_goes_on_at_the_end_the_answer_command_carries(
    monkeypatch: pytest.MonkeyPatch, closed_questions: list[tuple[str | None, str]], answered_by: str
) -> None:
    held = _route_turn_held("m-1", monkeypatch)

    async def ask_raised(session_id: str, ask_id: str) -> LoggedEvent:
        return _asked(ask_id)

    monkeypatch.setattr(ask_ends, "ask_raised", ask_raised)
    payload = {"ask_id": "a1", "answer": _ANSWER, "answered_by": answered_by}
    command = Command(3, "s1", "answer", payload, datetime.now(UTC), None, None)

    await execute_answer(cast(Any, SimpleNamespace(held=held, runtime="rt")), command)

    assert closed_questions == [("m-1", "a1")]


async def test_the_working_sign_goes_on_where_a_failed_raise_withdraws_its_ask(
    monkeypatch: pytest.MonkeyPatch, closed_questions: list[tuple[str | None, str]]
) -> None:
    held = _route_turn_held("m-1", monkeypatch)

    await ask_ends.withdraw_failed_ask(held, cast(Any, _UnheldWrite()), _asked("a1"))

    assert closed_questions == [("m-1", "a1")]


async def test_the_end_of_an_open_work_s_ask_moves_no_working_sign(
    monkeypatch: pytest.MonkeyPatch, closed_questions: list[tuple[str | None, str]]
) -> None:
    held = _route_turn_held("m-1", monkeypatch)
    of_work = replace(_asked("a1"), work_id="w-1")

    async def pending(session_id: str, turn: int, *, conn: Any) -> list[LoggedEvent]:
        return [of_work]

    monkeypatch.setattr(ask_ends, "pending_turn_asks", pending)

    await withdraw_work_asks(held, cast(Any, _UnheldWrite()), {"w-1": 1})

    assert closed_questions == []
