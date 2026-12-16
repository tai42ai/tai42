"""The engine whole, in the background tasks an earlier Claude Code left running."""

from __future__ import annotations

from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.protocol import EngineTurnFrame, EventFrame, TurnDoneFrame, TurnOpenedFrame

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_turn_engine import turn_frame
from ._engine_life import Holder, Life, a_first_turn, a_life, sent
from ._session_home import enter_session_home


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    enter_session_home(tmp_path, monkeypatch)


def work_events(holder: Holder) -> list[tuple[int, str]]:
    """Each event of a work's start or end, as its turn and its name."""
    return [
        (frame.turn, frame.event.name)
        for frame in sent(holder, EventFrame)
        if frame.event.name.startswith("background.")
    ]


async def runs_turn(life: Life, holder: Holder, number: int) -> None:
    """Run a platform turn to its result."""
    ended = len(sent(holder, TurnDoneFrame))
    holder.send(turn_frame(number))
    life.claude.play(frames.result(await life.next_message()))
    assert (await holder.next(TurnDoneFrame, ended + 1)).turn == number


# --- A task of an earlier Claude Code -------------------------------------------------------


def end_with_no_run() -> frames.Frame:
    """The end of a task Claude Code finds in the conversation it resumes, as the pinned binary writes it."""
    end = frames.task_notification("left", run_id="", tool_use_id="t9", status="stopped")
    del end["run_id"]
    return end


@asynchronous
async def test_the_end_of_an_earlier_claude_codes_task_is_no_works_in_a_turn_that_runs() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(end_with_no_run(), frames.text_delta("goes on"), frames.result(uuid))
        await holder.next(TurnDoneFrame)
        assert (1, "message.delta", "goes on") in holder.events()
        assert work_events(holder) == []
        await runs_turn(life, holder, 2)


@asynchronous
async def test_the_end_of_an_earlier_claude_codes_task_is_no_works_beside_a_held_turn() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("by itself"), end_with_no_run(), frames.result())
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame)).seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
        assert work_events(holder) == []
        await runs_turn(life, holder, 3)
