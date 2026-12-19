"""A run's read of its input's turn, offline: what the read learns from each logged event, and which ask it hands."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import AnswerFormat, InteractionRequest, InteractionResponse

from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.sessions import turn_wait
from tai42_skeleton.sessions.event_wait import WaitBoundPassedError, WaitSessionRemovedError
from tai42_skeleton.sessions.inputs import InputRecord
from tai42_skeleton.sessions.log import LoggedEvent
from tai42_skeleton.sessions.queue import Command

from ..._fakes.caller_identity import bound_caller_identity
from ..._interactions_store import configure_interactions_store

_NOW = datetime.now(UTC)


def _event(seq: int, turn: int, name: str, **data: Any) -> LoggedEvent:
    return LoggedEvent("s1", seq, turn, _NOW, name, data)


def _work_event(seq: int, turn: int, work_id: str, name: str, **data: Any) -> LoggedEvent:
    return LoggedEvent("s1", seq, turn, _NOW, name, data, work_id=work_id)


def _read(*events: LoggedEvent) -> turn_wait._TurnRead:
    read = turn_wait._TurnRead("s1", "in1")
    for event in events:
        read.take(event)
    return read


def test_the_turn_is_the_one_its_start_names_for_the_input() -> None:
    read = turn_wait._TurnRead("s1", "in1")
    assert read.take(_event(1, 0, "input.received", input_id="in1")) is False
    assert read.take(_event(2, 3, "turn.started", input_id="in0")) is False
    assert read.turn is None
    assert read.take(_event(3, 4, "turn.started", input_id="in1")) is True
    assert (read.turn, read.after) == (4, 3)


def test_the_end_carries_the_turn_s_stop_its_last_final_and_its_usage() -> None:
    read = _read(
        _event(1, 2, "turn.started", input_id="in1"),
        _event(2, 2, "message.final", text="first"),
        _event(3, 2, "message.final", text="last"),
        _event(4, 2, "usage", input_tokens=1, output_tokens=2, cost_usd=0.5),
        _event(5, 2, "turn.ended", stopped=True, cause="ask expired", duration_ms=9),
    )
    assert read.end() == {
        "turn": 2,
        "stopped": True,
        "cause": "ask expired",
        "message": "last",
        "usage": {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5},
    }


def test_a_work_s_final_and_usage_of_the_turn_are_never_the_turn_s_own() -> None:
    read = _read(
        _event(1, 2, "turn.started", input_id="in1"),
        _event(2, 2, "message.final", text="own"),
        _event(3, 2, "usage", input_tokens=1, output_tokens=2, cost_usd=0.5),
        _work_event(4, 2, "w1", "message.final", text="work"),
        _work_event(5, 2, "w1", "usage", input_tokens=7, output_tokens=8, cost_usd=0.25),
        _event(6, 2, "turn.ended", stopped=False, duration_ms=9),
    )
    assert read.end() == {
        "turn": 2,
        "stopped": False,
        "message": "own",
        "usage": {"input_tokens": 1, "output_tokens": 2, "cost_usd": 0.5},
    }


def test_an_end_with_no_final_or_an_empty_one_carries_no_message() -> None:
    for finals in ((), (_event(2, 1, "message.final", text=""),)):
        read = _read(_event(1, 1, "turn.started", input_id="in1"), *finals, _event(3, 1, "turn.ended", stopped=False))
        assert read.end() == {"turn": 1, "stopped": False, "usage": None}


def test_the_read_keeps_the_turn_s_answerable_asks_the_log_has_not_ended() -> None:
    read = _read(
        _event(1, 1, "turn.started", input_id="in1"),
        _event(2, 1, "ask", ask_id="a-confirm", answer_format="confirm"),
        _event(3, 1, "ask", ask_id="a-connect", answer_format="external", url="https://x"),
        _work_event(4, 1, "w1", "ask", ask_id="a-work", answer_format="text"),
        _event(5, 1, "ask", ask_id="a-call", answer_format="free", call_id="c1"),
        _event(6, 1, "ask", ask_id="a-ended", answer_format="text"),
        _event(7, 1, "ask.withdrawn", ask_id="a-ended", cause="stopped"),
        _event(8, 2, "ask", ask_id="a-other-turn", answer_format="text"),
    )
    assert list(read.asks) == ["a-confirm", "a-call"]


def test_the_input_s_drop_is_read_with_its_cause() -> None:
    read = _read(_event(1, 0, "input.dropped", input_id="in1", cause="session closed"))
    assert (read.dropped, read.turn) == ("session closed", None)


def _request(store: InteractionStore, iid: str) -> InteractionRequest:
    return InteractionRequest(
        interaction_id=iid,
        group_id=f"g-{iid}",
        question="?",
        answer_format=AnswerFormat.TEXT,
        reply_to=store.reply_key(iid),
        created_at=_NOW,
        timeout_at=_NOW + timedelta(seconds=60),
        audience="alice",
        audience_kind="human",
    )


async def test_the_oldest_ask_the_record_holds_pending_is_handed(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, fake_client_ctx: Any
) -> None:
    configure_interactions_store(monkeypatch)
    turn_wait.interactions_settings.cache_clear()
    monkeypatch.setattr(turn_wait, "client_ctx", fake_client_ctx)
    store = InteractionStore(turn_wait.interactions_settings().key_prefix)
    for iid in ("a1", "a2", "a3"):
        await store.add(fake_redis, _request(store, iid), idle_ttl=600)
    answered = InteractionResponse(interaction_id="a1", answer="x", answered_by="alice", answered_at=_NOW)
    await store.record_answer(fake_redis, answered, "g-a1", reply_ttl=60)
    asks = {iid: _event(seq, 1, "ask", ask_id=iid) for seq, iid in ((3, "a3"), (1, "a1"), (2, "a2"))}
    frame = await turn_wait._oldest_pending_ask(asks)
    assert frame is not None
    assert frame["interaction_id"] == "a2"
    turn_wait.interactions_settings.cache_clear()


async def test_no_ask_reads_no_record() -> None:
    assert await turn_wait._oldest_pending_ask({}) is None


async def test_a_restricted_key_reads_its_own_inputs_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    async def read_input(input_id: str) -> InputRecord:
        return InputRecord(input_id, "s1", _NOW, "hi", [], "api:sessions", "keyA", None, None)

    monkeypatch.setattr(turn_wait, "read_input", read_input)
    with bound_caller_identity("keyA", owner="alice"):
        await turn_wait._reached_input("s1", "in1")
    with bound_caller_identity("keyB", owner="alice"), pytest.raises(NotFoundError) as refused:
        await turn_wait._reached_input("s1", "in1")
    assert refused.value.message == "input in1 is not yours or does not exist"
    with bound_caller_identity("alice"):
        await turn_wait._reached_input("s1", "in1")


async def _waited_on(monkeypatch: pytest.MonkeyPatch, ends: BaseException) -> None:
    async def reached(*args: Any, **kwargs: Any) -> None:
        return None

    async def wait_on_session_log(*args: Any, **kwargs: Any) -> Any:
        raise ends

    monkeypatch.setattr(turn_wait, "reached_session", reached)
    monkeypatch.setattr(turn_wait, "_reached_input", reached)
    monkeypatch.setattr(turn_wait, "wait_on_session_log", wait_on_session_log)
    await turn_wait.wait_for_input_turn("s1", "in1")


async def test_a_session_removed_while_the_read_waits_is_refused_as_not_the_caller_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(NotFoundError) as refused:
        await _waited_on(monkeypatch, WaitSessionRemovedError("session s1 does not exist"))
    assert refused.value.message == "session s1 is not yours or does not exist"


async def test_a_read_past_its_bound_refuses_with_the_input_s_state(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(turn_wait.TurnWaitBoundError) as refused:
        await _waited_on(monkeypatch, WaitBoundPassedError("bound"))
    bound = turn_wait.sessions_settings().input_wait_max_seconds
    assert refused.value.message == f"the turn did not end within {bound} seconds; input in1 is queued"


def _engine_turn() -> Command:
    return Command(7, "s1", "engine_turn", {"frame_id": "fe1"}, _NOW, _NOW, "worker")


def _owed(
    monkeypatch: pytest.MonkeyPatch, *reads: set[str], engine_turns: Sequence[list[Command]] = ()
) -> tuple[list[str], list[str]]:
    """The session's unanswered messages and its pending engine turns, as each read in turn finds them; the sessions
    each was read of."""
    left = list(reads)
    read_of: list[str] = []
    turns_left = list(engine_turns)
    turns_read_of: list[str] = []

    async def unanswered_input_messages(session_id: str) -> frozenset[str]:
        read_of.append(session_id)
        return frozenset(left.pop(0))

    async def pending_engine_turns(session_id: str) -> list[Command]:
        turns_read_of.append(session_id)
        return turns_left.pop(0)

    monkeypatch.setattr(turn_wait, "unanswered_input_messages", unanswered_input_messages)
    monkeypatch.setattr(turn_wait, "pending_engine_turns", pending_engine_turns)
    return read_of, turns_read_of


def _read_until_answered(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """The wait on the log reads again at once until a read answers; the bound of each wait."""
    bounds: list[float | None] = []

    async def wait_on_session_log(session_id: str, read: Any, *, bound_seconds: float | None = None) -> Any:
        bounds.append(bound_seconds)
        while (answer := await read()) is None:
            pass
        return answer

    monkeypatch.setattr(turn_wait, "wait_on_session_log", wait_on_session_log)
    return bounds


async def test_the_messages_are_answered_once_none_of_them_is_owed_another_s_still_being_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_of, _turns_read_of = _owed(monkeypatch, {"m1", "m2", "other"}, {"m2", "other"}, {"other"})
    bounds = _read_until_answered(monkeypatch)
    await turn_wait.until_owed_replies_sent("s1", frozenset({"m1", "m2"}), engine_turns=False, bound_seconds=30)
    assert (read_of, bounds) == (["s1"] * 3, [30])


async def test_the_key_s_session_owes_its_engine_turn_s_final_until_its_command_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_of, turns_read_of = _owed(
        monkeypatch, set(), set(), set(), engine_turns=([_engine_turn()], [_engine_turn()], [])
    )
    bounds = _read_until_answered(monkeypatch)
    await turn_wait.until_owed_replies_sent("s1", frozenset(), engine_turns=True, bound_seconds=30)
    assert (read_of, turns_read_of, bounds) == (["s1"] * 3, ["s1"] * 3, [30])


async def test_a_session_target_s_session_is_not_read_for_engine_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    read_of, turns_read_of = _owed(monkeypatch, {"m1"}, set())
    _read_until_answered(monkeypatch)
    await turn_wait.until_owed_replies_sent("s1", frozenset({"m1"}), engine_turns=False, bound_seconds=30)
    assert (read_of, turns_read_of) == (["s1"] * 2, [])


async def test_a_removed_session_owes_no_message_and_a_bound_passed_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    ends: list[Exception] = [WaitSessionRemovedError("session s1 does not exist"), WaitBoundPassedError("bound")]

    async def wait_on_session_log(*args: Any, **kwargs: Any) -> Any:
        raise ends.pop(0)

    monkeypatch.setattr(turn_wait, "wait_on_session_log", wait_on_session_log)
    await turn_wait.until_owed_replies_sent("s1", frozenset({"m1"}), engine_turns=False, bound_seconds=30)
    with pytest.raises(WaitBoundPassedError, match=r"^bound$"):
        await turn_wait.until_owed_replies_sent("s1", frozenset({"m1"}), engine_turns=False, bound_seconds=30)
