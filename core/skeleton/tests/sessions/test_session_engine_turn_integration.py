"""The engine-originated turn on a REAL Postgres and Redis: the kind's ``open_turn``, its command, turn and refusals."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from tai42_contract.agent_kinds import (
    Acknowledged,
    EngineState,
    FinalMessage,
    HoldEnded,
    MessageDeltaEvent,
    MessageFinalEvent,
    MessageText,
    RuntimeRefused,
    SessionRuntime,
    TurnRuntime,
    TurnUsage,
    UsageEvent,
)
from tai42_contract.sessions import SessionInput
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, poll_until
from tai42_kit.utils.state_context import state_context

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.operations.sessions import fork_session, get_session, open_session
from tai42_skeleton.operations.sessions.input_seam import deliver_input
from tai42_skeleton.sessions import writes
from tai42_skeleton.sessions.actor import engine_turns, turns
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor.held import HoldEndedError
from tai42_skeleton.sessions.actor.running_holders import held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.queue import Command
from tai42_skeleton.sessions.streams import wake_holder

from .conftest import (
    ENGINE_ORIGIN,
    SESSIONS_DOOR,
    SentReplies,
    SessionWorld,
    call_held_between,
    commands_taken_and_done,
    deltas_published,
    engine_turn_left_by_a_lost_holder,
    holder_lost,
)

pytestmark = pytest.mark.integration


async def test_an_engine_event_opens_a_turn_bound_as_the_session_under_the_engine_door(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    turn = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    assert turn.turn == 1
    again = await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    assert again.turn == 1
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    await turn.emit(UsageEvent(frame_id="fe3", data=TurnUsage(input_tokens=2, output_tokens=1, cost_usd=0.5)))
    await turn.end()
    events = await world.events(session_id)
    (started,) = [event for event in events if event.event == "turn.started"]
    assert started.data == {"origin": {"source": "engine", "kind": "scheduled-wakeup"}}
    assert started.frame_id == "fe1"
    names = [event.event for event in events]
    assert names[names.index("turn.started") :] == ["turn.started", "message.final", "usage", "turn.ended"]
    assert (await get_session(session_id))["usage"]["cost_usd"] == 0.5
    with pytest.raises(RuntimeRefused, match=r"^turn 1 ended$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    await turn.emit(MessageFinalEvent(frame_id="fe4", data=FinalMessage(text="late")))
    (ended,) = await world.events_named(session_id, "error")
    assert ended.data == {"code": "turn_ended", "message": "turn 1 ended"}
    assert ended.turn == 0


async def test_an_engine_event_with_no_engine_up_under_the_holder_is_refused_at_turn_zero(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    holder = held_here(session_id)
    assert holder is not None
    write_command = writes.SessionWrite.write_command

    async def the_engine_ends_once_written(self: writes.SessionWrite, session_id: str, kind: str, payload: Any) -> int:
        # The engine's end is read before the drain executes its event's command: a command the release sees.
        command_id = await write_command(self, session_id, kind, payload)
        if kind == "engine_turn":
            holder.held.engine_up = False
        return command_id

    monkeypatch.setattr(writes.SessionWrite, "write_command", the_engine_ends_once_written)
    with pytest.raises(RuntimeRefused, match=r"^engine ended before the turn opened$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe9")
    (refused,) = await world.until_event(session_id, "error")
    assert refused.data == {"code": "engine_turn_refused", "message": "engine ended before the turn opened"}
    assert refused.turn == 0


async def test_an_engine_event_of_a_template_naming_a_deleted_tool_is_refused_at_turn_zero(world: SessionWorld) -> None:
    view = await open_session(agent=await world.agent_naming("engine_probe_gone"), keep_running=True)
    session_id = str(view["id"])
    await world.until_event(session_id, "session.opened")
    text = "tool engine_probe_gone does not exist (deleted)"
    with pytest.raises(RuntimeRefused, match=rf"^{re.escape(text)}$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe9")
    (refused,) = await world.until_event(session_id, "error")
    assert (refused.turn, refused.data) == (0, {"code": "held_name_gone", "message": text})
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]
    assert "turn.started" not in await world.event_names(session_id)
    assert await world.state(session_id) == "idle"


async def test_an_engine_event_through_an_ended_hold_is_refused_at_the_call(world: SessionWorld) -> None:
    session_id = await world.opened()
    await world.send(session_id, "hi")
    await world.until_event(session_id, "turn.ended")
    await world.released(session_id)
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe9")
    assert isinstance(refused.value.__cause__, HoldEndedError)


@pytest.mark.parametrize("frame_id", ["fe1", "fe2"], ids=["the frame its turn started on", "another frame"])
async def test_an_engine_event_through_a_hold_ended_with_its_turn_on_it_is_refused_as_the_fence_refuses(
    world: SessionWorld, frame_id: str
) -> None:
    session_id, _ = await world.opened_with_an_engine_turn()
    holder = held_here(session_id)
    assert holder is not None
    await stop_holders()
    assert holder.held.turn is not None
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await world.runtime.open_turn(ENGINE_ORIGIN, frame_id)
    assert isinstance(refused.value.__cause__, HoldEndedError)


async def test_an_engine_turn_s_delta_through_a_hold_ended_with_its_turn_on_it_is_refused_and_never_published(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, turn = await world.opened_with_an_engine_turn()
    holder = held_here(session_id)
    assert holder is not None
    published = deltas_published(monkeypatch)
    await stop_holders()
    assert holder.held.turn is not None
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await turn.emit(MessageDeltaEvent(frame_id="fe2", data=MessageText(text="late")))
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert published == []


async def test_an_engine_event_during_a_turn_is_refused_at_the_call(world: SessionWorld) -> None:
    session_id = await world.opened(keep_running=True)
    await world.turn_held(session_id, "long")
    with pytest.raises(RuntimeRefused, match=r"^a turn is running$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe5")
    world.kind.hold_turn.set()
    await world.until_event(session_id, "turn.ended")


async def test_an_engine_event_after_an_answered_turn_s_end_opens_once_its_command_is_done(
    world: SessionWorld, replies: SentReplies, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    replies.session_id = session_id
    reached, released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "finish_answered", call_held_between(reached, released, turns.finish_answered))
    with state_context(SESSIONS_DOOR):
        await deliver_input(
            session_id,
            SessionInput(text="hi"),
            reply_to={"route": "line", "address": "alice", "message_id": "m-1", "inbound_kind": "message"},
        )
    await asyncio.wait_for(reached.wait(), timeout=WAIT_TIMEOUT_S)
    assert await world.state(session_id) == "idle"
    assert await commands_taken_and_done(session_id, "input") == [(True, False)]
    opening = asyncio.create_task(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"))

    async def written() -> bool:
        return opening.done() or await _engine_turn_commands(session_id) == 1

    await poll_until(written)
    assert not opening.done(), opening.result()
    released.set()
    turn = await asyncio.wait_for(opening, timeout=WAIT_TIMEOUT_S)
    assert turn.turn == 2
    await turn.end()
    assert await commands_taken_and_done(session_id, "input") == [(True, True)]
    await world.until_event(session_id, "turn.ended", count=2)


def _end_write_held(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Every turn end write held until the second event is set; the first is set as one is reached."""
    reached, released = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(turns, "write_turn_end", call_held_between(reached, released, turns.write_turn_end))
    return reached, released


async def test_an_engine_event_after_a_turn_s_events_ended_is_taken_and_opens_behind_its_end(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    reached, released = _end_write_held(monkeypatch)
    await world.send(session_id, "hi")
    await asyncio.wait_for(reached.wait(), timeout=WAIT_TIMEOUT_S)
    assert await world.state(session_id) == "running"
    opening = asyncio.create_task(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"))

    async def written() -> bool:
        return opening.done() or await _engine_turn_commands(session_id) == 1

    await poll_until(written)
    assert not opening.done(), opening.result()
    released.set()
    turn = await asyncio.wait_for(opening, timeout=WAIT_TIMEOUT_S)
    assert turn.turn == 2
    await turn.end()
    events = await world.events(session_id)
    (ended,) = [index for index, event in enumerate(events) if event.event == "turn.ended" and event.turn == 1]
    (started,) = [index for index, event in enumerate(events) if event.event == "turn.started" and event.turn == 2]
    assert ended < started


async def _engine_turn_ending_held(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, TurnRuntime, asyncio.Event, asyncio.Task[None]]:
    """An engine turn on ``fe1`` whose ``end()`` holds at its end write: the session, the turn, the release, the end."""
    session_id, turn = await world.opened_with_an_engine_turn()
    await turn.emit(UsageEvent(frame_id="fe2", data=TurnUsage(input_tokens=2, output_tokens=1, cost_usd=0.5)))
    reached, released = _end_write_held(monkeypatch)
    ending = asyncio.create_task(turn.end())
    await asyncio.wait_for(reached.wait(), timeout=WAIT_TIMEOUT_S)
    return session_id, turn, released, ending


async def test_an_engine_turn_s_own_frame_after_its_end_and_before_its_end_write_is_refused_turn_ended(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, _, released, ending = await _engine_turn_ending_held(world, monkeypatch)
    before = await world.event_names(session_id)
    with pytest.raises(RuntimeRefused, match=r"^turn 1 ended$"):
        await world.runtime.open_turn(ENGINE_ORIGIN, "fe1")
    assert await world.event_names(session_id) == before
    released.set()
    await asyncio.wait_for(ending, timeout=WAIT_TIMEOUT_S)


async def test_an_engine_turn_s_emit_after_its_end_and_before_its_end_write_is_the_session_s_turn_ended_error(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, turn, released, ending = await _engine_turn_ending_held(world, monkeypatch)
    await turn.emit(MessageFinalEvent(frame_id="fe3", data=FinalMessage(text="late")))
    released.set()
    await asyncio.wait_for(ending, timeout=WAIT_TIMEOUT_S)
    (error,) = await world.events_named(session_id, "error")
    assert error.data == {"code": "turn_ended", "message": "turn 1 ended"}
    assert error.turn == 0
    assert [event.event for event in await world.events(session_id) if event.turn == 1][-2:] == ["usage", "turn.ended"]


async def test_a_second_end_of_an_engine_turn_before_its_end_write_does_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, turn, released, ending = await _engine_turn_ending_held(world, monkeypatch)
    await asyncio.wait_for(turn.end(), timeout=WAIT_TIMEOUT_S)
    assert not ending.done()
    released.set()
    await asyncio.wait_for(ending, timeout=WAIT_TIMEOUT_S)
    assert len(await world.events_named(session_id, "turn.ended")) == 1


async def _engine_turn_commands(session_id: str) -> int:
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT count(*) FROM session_commands WHERE session_id = %s AND kind = 'engine_turn'", (session_id,)
        )
        (written,) = await cursor.fetchone()
    return int(written)


async def test_an_event_presented_twice_behind_a_fork_opens_one_turn_and_the_second_call_writes_nothing(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    source = world.runtime
    forking = asyncio.Event()
    fork_released = asyncio.Event()
    world.kind.fork = call_held_between(forking, fork_released, world.kind.fork)  # type: ignore[method-assign]
    await fork_session(session_id)
    await asyncio.wait_for(forking.wait(), timeout=WAIT_TIMEOUT_S)
    calls = {asyncio.create_task(source.open_turn(ENGINE_ORIGIN, "fe1")) for _ in range(2)}

    async def both_written() -> bool:
        return await _engine_turn_commands(session_id) == 2

    await poll_until(both_written)
    fork_released.set()
    # The call whose command the queue holds first opens the turn, whichever call was made first.
    opened, waiting = await asyncio.wait(calls, timeout=WAIT_TIMEOUT_S, return_when=asyncio.FIRST_COMPLETED)
    assert (len(opened), len(waiting)) == (1, 1)
    turn = opened.pop().result()
    assert turn.turn == 1
    await turn.end()
    with pytest.raises(RuntimeRefused, match=r"^turn 1 ended$"):
        await asyncio.wait_for(waiting.pop(), timeout=WAIT_TIMEOUT_S)
    events = await world.events(session_id)
    assert [event.event for event in events].count("turn.started") == 1
    assert [event for event in events if event.event == "error"] == []


async def test_an_engine_turn_whose_command_is_read_before_its_wake_is_published_answers_its_call(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    holder = held_here(session_id)
    assert holder is not None
    read = asyncio.Event()
    pending_commands = holder_module.pending_commands

    async def read_noted(read_id: str) -> list[Command]:
        commands = await pending_commands(read_id)
        if any(command.kind == "engine_turn" for command in commands):
            read.set()
        return commands

    async def held_wake(woken: str, command_id: int) -> None:
        holder.poke()
        await park_until(read)
        await wake_holder(woken, command_id)

    monkeypatch.setattr(holder_module, "pending_commands", read_noted)
    monkeypatch.setattr(writes, "wake_holder", held_wake)
    turn = await asyncio.wait_for(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"), timeout=WAIT_TIMEOUT_S)
    assert turn.turn == 1
    await turn.end()
    events = await world.events(session_id)
    assert [event.event for event in events].count("turn.started") == 1
    assert [event for event in events if event.event == "error"] == []


async def test_an_engine_turn_whose_wake_fails_is_answered_when_its_holder_reads_its_queue(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    holder = held_here(session_id)
    assert holder is not None

    async def failed_wake(woken: str, command_id: int) -> None:
        raise ConnectionError("the wake stream is down")

    monkeypatch.setattr(writes, "wake_holder", failed_wake)
    turn = await asyncio.wait_for(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"), timeout=WAIT_TIMEOUT_S)
    assert turn.turn == 1
    assert holder.engine_turn_calls == {}
    assert await _engine_turn_commands(session_id) == 1
    await turn.end()
    events = await world.events(session_id)
    assert [event.event for event in events].count("turn.started") == 1
    assert [event for event in events if event.event == "error"] == []


async def test_an_engine_turn_call_whose_holder_stops_before_its_write_is_refused_and_writes_nothing(
    world: SessionWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await world.opened(keep_running=True)
    reading = asyncio.Event()
    read_released = asyncio.Event()
    held_identity = call_held_between(reading, read_released, engine_turns.bound_session_identity)
    monkeypatch.setattr(engine_turns, "bound_session_identity", held_identity)
    opener = asyncio.create_task(world.runtime.open_turn(ENGINE_ORIGIN, "fe1"))
    await asyncio.wait_for(reading.wait(), timeout=WAIT_TIMEOUT_S)
    await stop_holders()
    read_released.set()
    with pytest.raises(HoldEnded, match=rf"^the hold on session {session_id} has ended$") as refused:
        await asyncio.wait_for(opener, timeout=WAIT_TIMEOUT_S)
    assert isinstance(refused.value.__cause__, HoldEndedError)
    assert await _engine_turn_commands(session_id) == 0


async def test_an_engine_turn_the_kind_takes_up_inside_its_reattach_goes_on_under_the_next_holder(
    world: SessionWorld,
) -> None:
    session_id = await engine_turn_left_by_a_lost_holder(world)
    taken_up: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        assert acknowledged.turn is not None
        assert acknowledged.turn.frame_id == "fe1"
        try:
            taken_up.set_result(await rt.open_turn(ENGINE_ORIGIN, "fe1"))
        except (HoldEnded, RuntimeRefused) as refused:
            taken_up.set_exception(refused)
        return "mid_turn"

    world.kind.attach = attach  # type: ignore[method-assign]
    assert await hold_and_serve(session_id) is not None
    turn = await asyncio.wait_for(taken_up, timeout=WAIT_TIMEOUT_S)
    assert turn.turn == 1
    await turn.emit(MessageFinalEvent(frame_id="fe2", data=FinalMessage(text="woke up")))
    await turn.end()
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert names[names.index("turn.started") :] == ["turn.started", "message.final", "turn.ended"]
    assert [event for event in events if event.event == "error"] == []


async def test_a_new_frame_the_kind_presents_during_its_reattach_opens_its_turn_from_the_queue_after_it(
    world: SessionWorld,
) -> None:
    session_id = await world.opened(keep_running=True)
    await holder_lost(session_id)
    attach_returned = False
    answered_after_attach: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    presented: asyncio.Future[TurnRuntime] = asyncio.get_running_loop().create_future()

    async def present(rt: SessionRuntime) -> None:
        try:
            turn = await rt.open_turn(ENGINE_ORIGIN, "fe7")
        except (HoldEnded, RuntimeRefused) as refused:
            presented.set_exception(refused)
            return
        answered_after_attach.set_result(attach_returned)
        presented.set_result(turn)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        nonlocal attach_returned
        assert acknowledged.turn is None
        asyncio.get_running_loop().create_task(present(rt))
        attach_returned = True
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    assert await hold_and_serve(session_id) is not None
    turn = await asyncio.wait_for(presented, timeout=WAIT_TIMEOUT_S)
    assert await answered_after_attach
    assert turn.turn == 1
    await turn.emit(MessageFinalEvent(frame_id="fe8", data=FinalMessage(text="woke up")))
    await turn.end()
    events = await world.events(session_id)
    names = [event.event for event in events]
    assert names[names.index("turn.started") :] == ["turn.started", "message.final", "turn.ended"]
    (started,) = [event for event in events if event.event == "turn.started"]
    assert (started.frame_id, started.data) == ("fe7", {"origin": {"source": "engine", "kind": "scheduled-wakeup"}})
    assert [event for event in events if event.event in {"error", "session.failed"}] == []
    assert await commands_taken_and_done(session_id, "engine_turn") == [(True, True)]


async def test_an_engine_turn_whose_engine_reattaches_idle_ends_worker_lost(world: SessionWorld) -> None:
    session_id = await engine_turn_left_by_a_lost_holder(world)

    async def attach(rt: SessionRuntime, acknowledged: Acknowledged) -> EngineState:
        return "idle"

    world.kind.attach = attach  # type: ignore[method-assign]
    holder = await hold_and_serve(session_id)
    assert holder is not None
    (ended,) = await world.until_event(session_id, "turn.ended")
    assert ended.data == {"stopped": True, "cause": "worker lost", "duration_ms": 0}
    # The take-over holds the turn until its end write's reread returns, after the end is in the log.
    await poll_until(lambda: holder.held.turn is None)
    with pytest.raises(RuntimeRefused, match=r"^turn 1 ended$"):
        await holder.runtime.open_turn(ENGINE_ORIGIN, "fe1")
