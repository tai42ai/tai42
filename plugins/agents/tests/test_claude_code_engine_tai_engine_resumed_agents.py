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
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_turn_engine import turn_frame
from ._engine_home import DEADLINE_SECONDS
from ._engine_life import Holder, Life, a_life
from ._session_home import enter_session_home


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
