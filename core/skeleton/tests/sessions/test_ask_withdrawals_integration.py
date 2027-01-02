"""A session ask withdrawn, on a REAL Postgres and Redis: the session runs again where its turn goes on, and the
machinery's close is a command of the queue, executed again by the next holder where a hold lost it, and a close
that lands before its ask's persist refuses that persist, in every order of the two; a take-over withdraws the kind's
ask a lost holder logged and never persisted.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest
from tai42_contract.agent_kinds import Acknowledged, EngineState
from tai42_contract.app import tai42_app
from tai42_contract.interactions import AnswerFormat, AskAnswer
from tai42_contract.states import StateContext
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.interactions.ask.prepared import AskDraft
from tai42_skeleton.interactions.continuation_dispatch import EXPIRY_ANSWERED_BY
from tai42_skeleton.interactions.session_ask import SESSION_ANSWER_TOOL
from tai42_skeleton.interactions.withdrawal import withdraw_session_ask
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.operations.interactions import answer_interaction
from tai42_skeleton.operations.sessions import stop_session
from tai42_skeleton.operations.sessions.session_acts import stop_input
from tai42_skeleton.runs.chokepoint import resume_origin
from tai42_skeleton.sessions.actor import ask_ends, asks
from tai42_skeleton.sessions.actor.ask_ends import execute_withdraw
from tai42_skeleton.sessions.answer_continuation import session_answer
from tai42_skeleton.sessions.lifecycle import register_session_answer_tool

from .conftest import (
    SessionWorld,
    asks_stored,
    call_held_between,
    commands_taken_and_done,
    holder_failures,
    holder_lost,
    interaction_status,
    notifications_on_the_real_redis,
    taken_by_the_next_holder,
    until_commands_done,
    walked,
)

pytestmark = pytest.mark.integration

_ASKS = "ask_probe_withdrawals"


@pytest.fixture
async def asks_world(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    """The world with the interactions store on the live Redis and the ``session_answer`` continuation registered."""
    notifications_on_the_real_redis(monkeypatch)
    await register_session_answer_tool()
    yield world
    tai42_app.tools.remove_tool(SESSION_ANSWER_TOOL)


async def test_a_raise_whose_persist_fails_leaves_the_turn_running(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")

    async def persist_refused(self: AskDraft) -> Any:
        raise RuntimeError("the store refused the ask")

    monkeypatch.setattr(AskDraft, "persist", persist_refused)
    with pytest.raises(RuntimeError, match="the store refused the ask"):
        await world.runtime.ask("go on?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-ask")

    (withdrawn,) = await world.events_named(session_id, "ask.withdrawn")
    assert withdrawn.data["cause"] == "failed"
    assert await world.state(session_id) == "running"
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_a_lost_call_s_ask_withdrawn_while_the_engine_keeps_the_turn_leaves_it_running(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world

    @tai42_app.tools.tool(force=True)
    async def ask_probe_withdrawals(question: str) -> Any:
        """Ask the session's owner ``question`` and return the answer."""
        answered = await tai42_app.interactions.ask(question)
        assert isinstance(answered, AskAnswer)
        return answered.answer

    monkeypatch.setenv("TAI_AGENTS_DEFAULT_TOOLS", '["ask_probe_*"]')
    reset_all_settings()
    notifications_on_the_real_redis(monkeypatch)
    try:
        world.kind.bridge_calls = [("c1", _ASKS, {"question": "which one?"})]
        session_id = await world.opened()
        await world.turn_held(session_id, "pick")
        (asked,) = await world.until_event(session_id, "ask")
        assert await world.state(session_id) == "waiting"
        world.kind.bridge_calls = []

        async def mid_turn(rt: Any, acknowledged: Acknowledged) -> EngineState:
            return "mid_turn"

        monkeypatch.setattr(world.kind, "attach", mid_turn)
        await holder_lost(session_id)
        await taken_by_the_next_holder(session_id)

        (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
        assert withdrawn.data == {"ask_id": asked.data["ask_id"], "cause": "worker lost"}
        assert await world.state(session_id) == "running"
        world.kind.hold_turn.set()
        await world.until_event(session_id, "turn.ended")
    finally:
        tai42_app.tools.remove_tool(_ASKS)


async def _withdraw_rows(session_id: str) -> list[tuple[datetime, dict[str, Any]]]:
    """Each ``withdraw`` command of ``session_id`` as ``(written_at, payload)``, in the order they were written."""
    async with skeleton_reading(None) as conn:
        cursor = await conn.execute(
            "SELECT written_at, payload FROM session_commands WHERE session_id = %s AND kind = 'withdraw' ORDER BY id",
            (session_id,),
        )
        return [(written_at, dict(payload)) for written_at, payload in await cursor.fetchall()]


async def _ask_pending(world: SessionWorld) -> tuple[str, str]:
    """A session whose turn waits on the kind's pending ask, the machinery holding it; the session and the ask."""
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    (asked,) = await asks_stored(world, session_id)
    return session_id, str(asked.data["ask_id"])


def _close_lost(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Have the holder's execution of a ``withdraw`` reached and never ended; the event is set once it is reached."""
    reached = asyncio.Event()

    async def lost(holder: Any, command: Any) -> None:
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ask_ends, "execute_withdraw", lost)
    return reached


async def test_a_route_s_stop_naming_the_waiting_turn_s_input_withdraws_its_ask(asks_world: SessionWorld) -> None:
    world = asks_world
    session_id, ask_id = await _ask_pending(world)
    (started,) = await world.events_named(session_id, "turn.started")

    await stop_input(session_id, started.data["input_id"], "m-newer")

    (withdrawn,) = await world.until_event(session_id, "ask.withdrawn")
    (ended,) = await world.until_event(session_id, "turn.ended")
    await until_commands_done(world, session_id, "withdraw")
    assert withdrawn.data == {"ask_id": ask_id, "cause": "stopped"}
    assert ended.data["stopped"] is True
    assert await interaction_status(ask_id) == (None, "stopped")


async def test_a_stop_writes_each_withdrawal_and_its_close_in_one_transaction(asks_world: SessionWorld) -> None:
    world = asks_world
    session_id, ask_id = await _ask_pending(world)
    second = await world.runtime.ask("and then?", AnswerFormat.TEXT, on_expiry="resume", frame_id="f-second")

    await stop_session(session_id)

    withdrawn = await world.until_event(session_id, "ask.withdrawn", count=2)
    await until_commands_done(world, session_id, "withdraw", count=2)
    rows = await _withdraw_rows(session_id)
    expiry = {
        str(asked.data["ask_id"]): asked.data["expiry_at"] for asked in await world.events_named(session_id, "ask")
    }
    assert [event.data for event in withdrawn] == [
        {"ask_id": ask_id, "cause": "stopped"},
        {"ask_id": second, "cause": "stopped"},
    ]
    assert [payload for _, payload in rows] == [
        {**event.data, "expiry_at": expiry[event.data["ask_id"]]} for event in withdrawn
    ]
    assert [written_at for written_at, _ in rows] == [event.at for event in withdrawn]
    assert await interaction_status(ask_id) == (None, "stopped")
    assert await interaction_status(second) == (None, "stopped")


async def test_a_close_lost_after_the_withdrawal_committed_is_executed_by_the_next_holder(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id, ask_id = await _ask_pending(world)
    reached = _close_lost(monkeypatch)

    await stop_session(session_id)
    await asyncio.wait_for(reached.wait(), WAIT_TIMEOUT_S)
    await holder_lost(session_id)
    assert await world.state(session_id) == "idle"
    assert await interaction_status(ask_id) == ("pending", None)

    monkeypatch.setattr(ask_ends, "execute_withdraw", execute_withdraw)
    await walked(session_id)

    await until_commands_done(world, session_id, "withdraw")
    assert await interaction_status(ask_id) == (None, "stopped")
    with pytest.raises(ConflictError, match=f"^ask {ask_id} was withdrawn \\(stopped\\)$"):
        await answer_interaction(ask_id, True)


async def test_a_close_that_raised_fails_the_hold_and_the_next_holder_executes_it(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world = asks_world
    session_id, ask_id = await _ask_pending(world)
    refused = RuntimeError("the interactions store refused the close")

    async def refusing(interaction_id: str, cause: str, *, expiry_at: datetime) -> bool:
        raise refused

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", refusing)
    await stop_session(session_id)

    await world.until_holder_failed(caplog, session_id)
    assert holder_failures(caplog, session_id) == [refused]
    assert await commands_taken_and_done(session_id, "withdraw") == [(True, False)]
    assert await interaction_status(ask_id) == ("pending", None)

    monkeypatch.setattr(ask_ends, "withdraw_session_ask", withdraw_session_ask)
    await taken_by_the_next_holder(session_id)

    await until_commands_done(world, session_id, "withdraw")
    assert await interaction_status(ask_id) == (None, "stopped")


async def test_a_close_of_an_ask_answered_meanwhile_is_done_and_writes_nothing(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id, ask_id = await _ask_pending(world)
    reached = _close_lost(monkeypatch)
    await stop_session(session_id)
    await asyncio.wait_for(reached.wait(), WAIT_TIMEOUT_S)
    await holder_lost(session_id)
    monkeypatch.setattr(ask_ends, "execute_withdraw", execute_withdraw)

    await answer_interaction(ask_id, True)

    await until_commands_done(world, session_id, "withdraw")
    await until_commands_done(world, session_id, "answer")
    assert await interaction_status(ask_id) == ("answered", None)
    assert world.kind.answers == []


async def _withdrawn_while_persisting(
    world: SessionWorld,
    monkeypatch: pytest.MonkeyPatch,
    persisted_by: Callable[[AskDraft], Awaitable[Any]] = AskDraft.persist,
) -> tuple[str, asyncio.Event, asyncio.Task[str]]:
    """The kind's ask raised with its persist ``persisted_by`` held, and the session stopped so its withdrawal is logged
    meanwhile.

    The session, the event that releases the persist, and the raise.
    """
    persisting, persist = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(AskDraft, "persist", call_held_between(persisting, persist, persisted_by))
    session_id = await world.opened(keep_running=True)
    await world.turn_held(session_id, "deploy")
    raising = asyncio.create_task(
        world.runtime.ask("go on?", AnswerFormat.CONFIRM, on_expiry="resume", frame_id="f-ask")
    )
    await asyncio.wait_for(persisting.wait(), WAIT_TIMEOUT_S)

    await stop_session(session_id)
    await world.until_event(session_id, "ask.withdrawn")
    return session_id, persist, raising


def _deliveries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The session of each ask the raise hands its delivery, recorded before it is delivered."""
    delivered: list[str] = []
    deliver = asks.deliver_session_ask

    async def recorded(prepared: Any, session_id: str) -> None:
        delivered.append(session_id)
        await deliver(prepared, session_id)

    monkeypatch.setattr(asks, "deliver_session_ask", recorded)
    return delivered


async def test_a_close_executed_before_its_ask_persists_refuses_the_persist_and_an_answer_meets_the_withdrawal(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    delivered = _deliveries(monkeypatch)
    session_id, persist, raising = await _withdrawn_while_persisting(world, monkeypatch)
    await until_commands_done(world, session_id, "withdraw")

    persist.set()
    ask_id = await raising

    assert await interaction_status(ask_id) == (None, "stopped")
    assert delivered == []
    with pytest.raises(ConflictError, match=f"^ask {ask_id} was withdrawn \\(stopped\\)$"):
        await answer_interaction(ask_id, True)


async def test_a_raise_that_fails_after_its_ask_was_withdrawn_logs_no_second_end(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world

    async def persist_refused(draft: AskDraft) -> Any:
        raise RuntimeError("the store refused the ask")

    session_id, persist, raising = await _withdrawn_while_persisting(world, monkeypatch, persist_refused)
    persist.set()
    with pytest.raises(RuntimeError, match="the store refused the ask"):
        await raising

    await until_commands_done(world, session_id, "withdraw")
    assert [event.data["cause"] for event in await world.events_named(session_id, "ask.withdrawn")] == ["stopped"]


async def test_a_raise_cancelled_once_its_persist_landed_leaves_its_ask_to_its_close(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    delivered = _deliveries(monkeypatch)
    persisted = AskDraft.persist

    async def persisted_then_cancelled(draft: AskDraft) -> Any:
        await persisted(draft)
        raise asyncio.CancelledError

    closing = asyncio.Event()
    monkeypatch.setattr(ask_ends, "execute_withdraw", call_held_between(asyncio.Event(), closing, execute_withdraw))
    session_id, persist, raising = await _withdrawn_while_persisting(world, monkeypatch, persisted_then_cancelled)

    persist.set()
    with pytest.raises(asyncio.CancelledError):
        await raising
    (asked,) = await world.events_named(session_id, "ask")
    ask_id = str(asked.data["ask_id"])
    assert await interaction_status(ask_id) == ("pending", None)

    closing.set()
    await until_commands_done(world, session_id, "withdraw")
    assert await interaction_status(ask_id) == (None, "stopped")
    assert delivered == []
    with pytest.raises(ConflictError, match=f"^ask {ask_id} was withdrawn \\(stopped\\)$"):
        await answer_interaction(ask_id, True)


async def test_a_close_lost_before_its_ask_persisted_is_executed_on_the_persisted_ask_by_the_next_holder(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    delivered = _deliveries(monkeypatch)
    reached = _close_lost(monkeypatch)
    session_id, persist, raising = await _withdrawn_while_persisting(world, monkeypatch)
    await asyncio.wait_for(reached.wait(), WAIT_TIMEOUT_S)

    persist.set()
    ask_id = await raising
    assert delivered == []
    assert await interaction_status(ask_id) == ("pending", None)

    await holder_lost(session_id)
    monkeypatch.setattr(ask_ends, "execute_withdraw", execute_withdraw)
    await walked(session_id)

    await until_commands_done(world, session_id, "withdraw")
    assert await interaction_status(ask_id) == (None, "stopped")


async def _raise_lost_before_its_persist(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    """A session whose turn waits on the kind's ask its lost holder logged and never persisted; the session and the
    ask."""
    world.kind.ask_in_turn = {"question": "go on?", "answer_format": "confirm", "on_expiry": "resume"}
    persist = AskDraft.persist
    persisting = asyncio.Event()
    monkeypatch.setattr(AskDraft, "persist", call_held_between(persisting, asyncio.Event(), persist))
    session_id = await world.opened()
    await world.turn_held(session_id, "deploy")
    await asyncio.wait_for(persisting.wait(), WAIT_TIMEOUT_S)
    (asked,) = await world.events_named(session_id, "ask")
    ask_id = str(asked.data["ask_id"])
    assert await world.state(session_id) == "waiting"
    world.kind.ask_in_turn = None
    monkeypatch.setattr(AskDraft, "persist", persist)
    await holder_lost(session_id)
    assert await interaction_status(ask_id) == (None, None)
    return session_id, ask_id


def _attached(world: SessionWorld, monkeypatch: pytest.MonkeyPatch, engine_state: EngineState) -> list[Acknowledged]:
    """Have the kind's ``attach`` report ``engine_state``; each acknowledgement it is handed, in order."""
    seen: list[Acknowledged] = []

    async def attach(rt: Any, acknowledged: Acknowledged) -> EngineState:
        seen.append(acknowledged)
        return engine_state

    monkeypatch.setattr(world.kind, "attach", attach)
    return seen


async def test_a_take_over_withdraws_the_ask_its_lost_holder_never_persisted_and_the_turn_goes_on(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id, ask_id = await _raise_lost_before_its_persist(world, monkeypatch)
    seen = _attached(world, monkeypatch, "mid_turn")

    await taken_by_the_next_holder(session_id)

    async def attached() -> bool:
        return bool(seen)

    await poll_until(attached)
    assert [acknowledged.asks for acknowledged in seen] == [[]]
    await until_commands_done(world, session_id, "withdraw")
    withdrawn = await world.events_named(session_id, "ask.withdrawn")
    assert [event.data for event in withdrawn] == [{"ask_id": ask_id, "cause": "worker lost"}]
    assert await world.state(session_id) == "running"
    assert await world.events_named(session_id, "turn.ended") == []
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_a_take_over_that_ends_the_turn_ends_the_never_persisted_ask_once(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id, ask_id = await _raise_lost_before_its_persist(world, monkeypatch)
    _attached(world, monkeypatch, "gone")

    await taken_by_the_next_holder(session_id)

    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data["cause"] == "worker lost"
    await until_commands_done(world, session_id, "withdraw")
    withdrawn = await world.events_named(session_id, "ask.withdrawn")
    assert [event.data for event in withdrawn] == [{"ask_id": ask_id, "cause": "worker lost"}]


async def test_a_take_over_leaves_a_never_persisted_ask_its_answer_command_ends(
    asks_world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = asks_world
    session_id, ask_id = await _raise_lost_before_its_persist(world, monkeypatch)
    seen = _attached(world, monkeypatch, "mid_turn")

    context = StateContext(door="continuation", candidates=None, thread=session_id, run=None)
    with state_context(context), resume_origin(ask_id):
        await session_answer(ask_id, {"answer": None, "reply_to": None, "params": None}, EXPIRY_ANSWERED_BY)

    (expired,) = await world.until_event(session_id, "ask.expired")
    assert expired.data == {"ask_id": ask_id, "on_expiry": "resume"}
    await until_commands_done(world, session_id, "answer")
    assert await world.events_named(session_id, "ask.withdrawn") == []
    assert [[ask.ask_id for ask in acknowledged.asks] for acknowledged in seen] == [[ask_id]]
    assert await world.state(session_id) == "running"
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")
