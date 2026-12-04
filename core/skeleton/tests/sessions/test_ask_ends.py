"""A session ask's end is read off who resolved it, never off the value; a bridge call's ask returns or raises it; a
withdrawal's close hands the waiting call its withdrawal, then closes the ask in the machinery once its raise has
persisted it; a take-over withdraws an unheld ask only where nothing ended it and no ``answer`` command awaits it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.agent_kinds import AskAnswered, AskExpired, AskWithdrawn
from tai42_contract.interactions import AskAnswer
from tai42_contract.secrets import SecretValue

from tai42_skeleton.interactions.ask.errors import InteractionTimeoutError
from tai42_skeleton.interactions.continuation_dispatch import CANCEL_ANSWERED_BY, EXPIRY_ANSWERED_BY
from tai42_skeleton.sessions.actor import ask_ends
from tai42_skeleton.sessions.actor.ask_ends import (
    answer_outcome,
    close_if_ended,
    execute_withdraw,
    withdraw_unheld_asks,
)
from tai42_skeleton.sessions.actor.asks import call_answer
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.queue import Command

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


def test_a_bridge_call_s_withdrawn_ask_fails_with_the_withdrawal() -> None:
    with pytest.raises(ToolError, match=r"^ask a1 was withdrawn \(cancelled\)$"):
        call_answer("a1", AskWithdrawn(cause="cancelled"), 60, sensitive=False)


@dataclass
class _Held:
    """The holder's view of its session a ``withdraw`` reads: its token, its waiters, its raises, its fenced writes."""

    acts: list[tuple[Any, ...]] = field(default_factory=list)
    ask_waiters: dict[str, asyncio.Future[Any]] = field(default_factory=dict)
    ask_raises: dict[str, asyncio.Event] = field(default_factory=dict)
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


def _withdraw(*, taken: bool) -> Command:
    now = datetime.now(UTC)
    return Command(
        id=7,
        session_id="s1",
        kind="withdraw",
        payload={"ask_id": "a1", "cause": "work ended"},
        written_at=now,
        taken_at=now if taken else None,
        taken_by="lost-hold" if taken else None,
    )


@pytest.fixture
def closes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The machinery closes the ``withdraw`` makes, recorded in order."""
    made: list[tuple[Any, ...]] = []

    async def close(interaction_id: str, cause: str) -> bool:
        made.append(("close", interaction_id, cause))
        return True

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", close)
    return made


async def test_a_withdraw_hands_the_waiting_call_its_withdrawal_then_closes_the_ask(
    closes: list[tuple[Any, ...]],
) -> None:
    held = _Held(acts=closes)
    waiter: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    held.ask_waiters["a1"] = waiter

    await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=False))

    assert waiter.result() == AskWithdrawn(cause="work ended")
    assert held.ask_waiters == {}
    assert closes == [("take", 7, "hold-1"), ("close", "a1", "work ended"), ("done", 7)]


async def test_a_withdraw_a_lost_hold_took_is_closed_again_with_no_waiter_to_hand(
    closes: list[tuple[Any, ...]],
) -> None:
    held = _Held(acts=closes)

    await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=True))

    assert closes == [("close", "a1", "work ended"), ("done", 7)]


async def test_a_withdraw_of_an_ask_whose_raise_is_in_flight_closes_it_once_its_persist_ended(
    closes: list[tuple[Any, ...]],
) -> None:
    held = _Held(acts=closes)
    persisted = asyncio.Event()
    held.ask_raises["a1"] = persisted
    withdrawing = asyncio.create_task(execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=False)))
    for _ in range(5):
        await asyncio.sleep(0)

    closes.append(("persisted",))
    persisted.set()
    await withdrawing

    assert closes == [("take", 7, "hold-1"), ("persisted",), ("close", "a1", "work ended"), ("done", 7)]


async def test_a_close_that_raises_leaves_the_withdraw_not_done(monkeypatch: pytest.MonkeyPatch) -> None:
    held = _Held()

    async def refused(interaction_id: str, cause: str) -> bool:
        raise RuntimeError("the interactions store refused the close")

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", refused)

    with pytest.raises(RuntimeError, match="refused the close"):
        await execute_withdraw(cast(Any, SimpleNamespace(held=held)), _withdraw(taken=False))
    assert held.acts == [("take", 7, "hold-1")]


@pytest.mark.parametrize(
    ("end", "data", "closed", "ended"),
    [
        (None, None, [], False),
        ("ask.withdrawn", {"ask_id": "a1", "cause": "worker lost"}, [("close", "a1", "worker lost")], True),
        ("ask.answered", {"ask_id": "a1", "by": "alice"}, [], True),
        ("ask.expired", {"ask_id": "a1"}, [], True),
    ],
)
async def test_a_persisted_ask_s_end_is_read_and_a_withdrawal_closes_it(
    closes: list[tuple[Any, ...]],
    monkeypatch: pytest.MonkeyPatch,
    end: str | None,
    data: dict[str, Any] | None,
    closed: list[tuple[Any, ...]],
    ended: bool,
) -> None:
    asked = LoggedEvent(session_id="s1", seq=1, turn=1, at=datetime.now(UTC), event="ask", data={"ask_id": "a1"})

    async def ask_ended(of: LoggedEvent) -> LoggedEvent | None:
        assert of is asked
        if end is None or data is None:
            return None
        return LoggedEvent(session_id="s1", seq=2, turn=1, at=datetime.now(UTC), event=end, data=data)

    monkeypatch.setattr(ask_ends, "ask_ended", ask_ended)

    assert await close_if_ended(asked) is ended
    assert closes == closed


def _asked(ask_id: str) -> LoggedEvent:
    return LoggedEvent(session_id="s1", seq=1, turn=1, at=datetime.now(UTC), event="ask", data={"ask_id": ask_id})


@dataclass
class _UnheldWrite:
    """The fenced write a take-over's withdrawal writes in, its appends and commands recorded."""

    acts: list[tuple[Any, ...]] = field(default_factory=list)
    conn: object = field(default_factory=object)

    async def append(self, session_id: str, turn: int, event: str, data: dict[str, Any]) -> None:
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
    held = SimpleNamespace(session_id="s1", reread=reread)

    await withdraw_unheld_asks(cast(Any, held), cast(Any, write), [ended_since, awaited, lost])

    withdrawn = {"ask_id": "lost", "cause": "worker lost"}
    assert write.acts == [("append", "ask.withdrawn", withdrawn), ("command", "withdraw", withdrawn)]
