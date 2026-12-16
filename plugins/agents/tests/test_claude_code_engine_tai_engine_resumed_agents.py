"""The engine whole, in whose work an agent's acts are once another task than its launcher resumed it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    AskFrame,
    AskRaisedFrame,
    EngineTurnFrame,
    EventFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_turn_engine import turn_frame
from ._engine_life import Holder, Life, a_held_turn_left, a_life, credentials, has_read, sent, stopped
from ._session_home import enter_session_home
from ._waits import DEADLINE_SECONDS, until


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    enter_session_home(tmp_path, monkeypatch)


def started(holder: Holder) -> list[tuple[int, Any]]:
    """Each ``background.started`` written, as the turn and the work it is written on."""
    return [
        (frame.turn, frame.work_id)
        for frame in holder.read
        if isinstance(frame, EventFrame) and frame.event.name == "background.started"
    ]


async def asked_for(life: Life, holder: Holder, agent_id: str) -> tuple[int, Any]:
    """Have the agent ask a permission, and return the turn and the work the ask was sent as."""
    asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="x", agent_id=agent_id))
    async with asyncio.timeout(DEADLINE_SECONDS):
        asked = await holder.next(AskFrame)
    holder.send(AskRaisedFrame(seq=asked.seq, error="no one is there"))
    await asyncio.wait_for(asking, DEADLINE_SECONDS)
    return asked.turn, asked.work_id


async def first_turn_with_two_agents(life: Life, holder: Holder) -> None:
    """Turn 1: the main thread launches agent ``b``, which ends, and agent ``w``, which goes on."""
    holder.send(turn_frame(1))
    uuid = await life.next_message()
    life.claude.play(
        frames.agent_call("tb"),
        frames.task_started("b", run_id="b1", tool_use_id="tb"),
        frames.task_notification("b", run_id="b1", tool_use_id="tb"),
        frames.agent_call("tw"),
        frames.task_started("w", run_id="w1", tool_use_id="tw"),
        frames.result(uuid),
    )
    await holder.next(TurnDoneFrame)


@asynchronous
async def test_an_agent_a_work_resumes_between_turns_is_that_works() -> None:
    async with a_life() as (life, holder):
        await first_turn_with_two_agents(life, holder)
        life.claude.play(
            frames.agent_call("w-send", name="SendMessage", by="tw"),
            frames.task_started("b", run_id="b2", tool_use_id="w-send"),
        )
        assert await asked_for(life, holder, "b") == (1, "b2")
        assert started(holder) == [(1, ABSENT), (1, ABSENT), (1, "w1")]
        assert [frame for frame in holder.read if isinstance(frame, EngineTurnFrame)] == []


@asynchronous
async def test_a_later_message_of_two_agents_that_resumed_each_other_is_read() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(
            frames.agent_call("ta"),
            frames.task_started("a", run_id="a1", tool_use_id="ta"),
            frames.agent_call("tb"),
            frames.task_started("b", run_id="b1", tool_use_id="tb"),
            frames.task_notification("b", run_id="b1", tool_use_id="tb"),
            frames.agent_call("a-send", name="SendMessage", by="ta"),
            frames.task_started("b", run_id="b2", tool_use_id="a-send"),
            frames.task_notification("a", run_id="a1", tool_use_id="ta"),
            frames.agent_call("b-send", name="SendMessage", by="tb"),
            frames.task_started("a", run_id="a2", tool_use_id="b-send"),
            frames.task_notification("b", run_id="b2", tool_use_id="a-send"),
            frames.task_notification("a", run_id="a2", tool_use_id="b-send"),
            frames.task_notification("a", run_id="a2", tool_use_id="b-send"),
            frames.result(uuid),
        )
        async with asyncio.timeout(DEADLINE_SECONDS):
            await holder.next(TurnDoneFrame)


@asynchronous
async def test_an_agent_the_main_thread_resumes_is_the_turns_though_its_launchers_work_is_open() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(
            frames.agent_call("tw"),
            frames.task_started("w", run_id="w1", tool_use_id="tw"),
            frames.agent_call("tb", by="tw"),
            frames.task_started("b", run_id="b1", tool_use_id="tb", parent_task_id="w"),
            frames.task_notification("b", run_id="b1", tool_use_id="tb"),
            frames.result(uuid),
        )
        await holder.next(TurnDoneFrame)
        holder.send(turn_frame(2))
        await life.next_message()
        life.claude.play(
            frames.agent_call("send", name="SendMessage"),
            frames.task_started("b", run_id="b2", tool_use_id="send", parent_task_id="w"),
        )
        assert await asked_for(life, holder, "b") == (2, "b2")
        assert started(holder) == [(1, ABSENT), (1, "w1"), (2, ABSENT)]


@asynchronous
async def test_an_agent_a_work_resumes_and_waits_for_acts_for_that_work() -> None:
    async with a_life() as (life, holder):
        await first_turn_with_two_agents(life, holder)
        life.claude.play(
            frames.agent_call("w-send", name="SendMessage", by="tw"),
            frames.task_started("b", run_id="b2", tool_use_id="w-send", is_backgrounded=False) | {"awaited": True},
        )
        assert await asked_for(life, holder, "b") == (1, "w1")
        assert [frame for frame in holder.read if isinstance(frame, EngineTurnFrame | TurnFrame)] == []


# --- An open work's agent that a turn of Claude Code's own resumed --------------------------


async def an_open_works_agent_resumed_in_a_held_turn(life: Life, holder: Holder) -> int:
    """Have the agent ``b`` of the open work ``w`` resumed in a turn that ended: the ``seq`` that turn asks by."""
    holder.send(turn_frame(1))
    uuid = await life.next_message()
    life.claude.play(
        frames.agent_call("tw"),
        frames.task_started("w", run_id="w1", tool_use_id="tw"),
        frames.agent_call("tb", by="tw"),
        frames.task_started("b", run_id="b1", tool_use_id="tb", parent_task_id="w", is_backgrounded=False),
        frames.task_notification("b", run_id="b1", tool_use_id="tb"),
        frames.result(uuid),
    )
    await holder.next(TurnDoneFrame)
    life.claude.play(
        frames.agent_call("send", name="SendMessage"),
        frames.task_started("b", run_id="b2", tool_use_id="send", parent_task_id="w"),
        frames.result(),
    )
    return (await holder.next(EngineTurnFrame)).seq


async def told_of_the_resumed_agent(life: Life, holder: Holder) -> list[tuple[int, str]]:
    """End the open work, and return each event of the resumed agent's told by then: its turn and its name."""
    life.claude.play(frames.task_notification("w", run_id="w1", tool_use_id="tw"))

    def finished() -> list[tuple[int, Any, str]]:
        events = [(frame.turn, frame.work_id, frame.event.name) for frame in sent(holder, EventFrame)]
        return [event for event in events if event[1:] == ("w1", "background.finished")]

    await holder.until(finished)
    assert finished() == [(1, "w1", "background.finished")]
    return [(frame.turn, frame.event.name) for frame in sent(holder, EventFrame) if frame.work_id == "b2"]


async def speaks(life: Life) -> None:
    """Have the resumed agent speak, under its first launch as Claude Code names it, and end."""
    await has_read(
        life,
        frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="tb"),
        frames.task_notification("b", run_id="b2", tool_use_id="send"),
    )


@pytest.mark.parametrize("is_crossed", [False, True])
@asynchronous
async def test_what_it_did_before_the_turns_number_is_told_as_that_turns_work(is_crossed: bool) -> None:
    async with a_life() as (life, holder):
        seq = await an_open_works_agent_resumed_in_a_held_turn(life, holder)
        await speaks(life)
        holder.send(turn_frame(2) if is_crossed else TurnOpenedFrame(seq=seq, turn=2))
        await holder.until(lambda: started(holder) == [(1, ABSENT), (2, ABSENT)])
        assert await told_of_the_resumed_agent(life, holder) == [(2, "tool.call"), (2, "background.finished")]
        assert stopped(life) == []


@pytest.mark.parametrize("speaks_first", [False, True])
@asynchronous
async def test_what_it_did_is_told_nowhere_where_the_turn_is_refused(speaks_first: bool) -> None:
    async with a_life() as (life, holder):
        seq = await an_open_works_agent_resumed_in_a_held_turn(life, holder)
        if speaks_first:
            await speaks(life)
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await holder.until(lambda: not life.engine._drive.holds_engine_turn)
        if not speaks_first:
            await speaks(life)
        assert await told_of_the_resumed_agent(life, holder) == []
        assert started(holder) == [(1, ABSENT)]
        await life.acted()
        assert stopped(life) == ([] if speaks_first else ["b"])


# --- An agent of a held turn that an open work resumes before that turn's number ------------


async def the_work_w_runs(life: Life, holder: Holder) -> None:
    """Turn 1: the main thread launches agent ``w``, which goes on."""
    holder.send(turn_frame(1))
    uuid = await life.next_message()
    life.claude.play(
        frames.agent_call("tw"), frames.task_started("w", run_id="w1", tool_use_id="tw"), frames.result(uuid)
    )
    await holder.next(TurnDoneFrame)


def launched_b() -> list[frames.Frame]:
    return [frames.agent_call("tb"), frames.task_started("b", run_id="b1", tool_use_id="tb")]


def resumed_by_w() -> list[frames.Frame]:
    return [
        frames.agent_call("send", name="SendMessage", by="tw"),
        frames.task_started("b", run_id="b2", tool_use_id="send"),
    ]


async def answered(life: Life, holder: Holder, seq: int, answer: str) -> None:
    """Answer the held turn that asks by ``seq`` as ``answer`` says, and wait until it has left."""
    if answer == "refused":
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await holder.until(lambda: not life.engine._drive.holds_engine_turn)
    elif answer == "numbered":
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
    else:
        holder.send(turn_frame(2))
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
    await life.acted()


@pytest.mark.parametrize("answer", ["numbered", "crossed", "refused"])
@asynchronous
async def test_an_agent_an_open_work_resumes_before_the_number_of_the_turn_that_launched_it_is_that_works(
    answer: str,
) -> None:
    async with a_life() as (life, holder):
        await the_work_w_runs(life, holder)
        seq = await a_held_turn_left(
            life, holder, *launched_b(), frames.task_notification("b", run_id="b1", tool_use_id="tb")
        )
        await has_read(life, *resumed_by_w())
        await answered(life, holder, seq, answer)
        assert await asked_for(life, holder, "b") == (1, "b2")
        await speaks(life)
        assert await told_of_the_resumed_agent(life, holder) == [(1, "tool.call"), (1, "background.finished")]
        assert life.engine._tasks.open_works() == set()
        assert stopped(life) == []
        assert len(sent(holder, EngineTurnFrame)) == 1
        holder.send(credentials("c-2", model="two"))
        await until(lambda: len(life.clients) == 2)


@asynchronous
async def test_the_stop_of_a_refused_turns_agent_spares_the_run_an_open_work_resumed() -> None:
    async with a_life() as (life, holder):
        await the_work_w_runs(life, holder)
        seq = await a_held_turn_left(life, holder, *launched_b())
        await has_read(
            life,
            frames.text_delta("the next"),
            frames.task_notification("b", run_id="b1", tool_use_id="tb"),
            frames.result(),
            *resumed_by_w(),
        )
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await holder.next(EngineTurnFrame, 2)
        await life.acted()
        assert stopped(life) == []
        assert life.engine._tasks.open_works() == {"w1", "b2"}
