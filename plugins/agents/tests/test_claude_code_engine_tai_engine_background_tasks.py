"""The engine whole, in the background tasks of a held turn, of a refused one, and of an earlier Claude Code."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tai42_agents.claude_code.engine.protocol import (
    EngineTurnFrame,
    EventFrame,
    FatalFrame,
    RewindFrame,
    RewindResultFrame,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous
from ._claude_sdk_fake import UNREADABLE_LINE
from ._claude_turn_engine import turn_frame
from ._engine_conversation import Session
from ._engine_life import CANCELLED, Holder, Life, a_first_turn, a_life, credentials, sent
from ._session_home import enter_session_home
from ._waits import until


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


# --- A task of a held turn ------------------------------------------------------------------


def background_command(task_id: str = "k", *, run_id: str = "r", is_backgrounded: bool = True) -> list[frames.Frame]:
    """A command's call and start, its tool use named after its run."""
    start = frames.task_started(
        task_id, run_id=run_id, tool_use_id=f"{run_id}-call", task_type="local_bash", is_backgrounded=is_backgrounded
    )
    return [frames.agent_call(f"{run_id}-call", name="Bash"), start]


def end_of_command(task_id: str = "k", *, run_id: str = "r") -> frames.Frame:
    return frames.task_notification(task_id, run_id=run_id, tool_use_id=f"{run_id}-call")


async def has_read(life: Life, *played: frames.Frame) -> None:
    """Play frames, and wait until the engine has read every one."""
    drive = life.engine._drive
    life.claude.play(frames.state_changed("running"))
    await until(lambda: not drive.is_idle)
    life.claude.play(*played, frames.state_changed("idle"))
    await until(lambda: drive.is_idle)


def stopped(life: Life) -> list[str]:
    """The tasks Claude Code was asked to stop, in order."""
    return [request["task_id"] for request in life.claude.requests if request["subtype"] == "stop_task"]


async def a_held_turn_left(life: Life, holder: Holder, *left: frames.Frame) -> int:
    """Have a turn of Claude Code's own that ended held, ``left`` written in it: the ``seq`` it asks by."""
    await has_read(life, *left, frames.result())
    return (await holder.next(EngineTurnFrame)).seq


async def given_new_credentials(life: Life, holder: Holder) -> None:
    holder.send(credentials("c-2", model="two"))
    await holder.taken("c-2")
    await life.acted()


@pytest.mark.parametrize("is_crossed", [False, True])
@asynchronous
async def test_new_credentials_wait_for_the_work_a_held_turn_started(is_crossed: bool) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        seq = await a_held_turn_left(life, holder, *background_command())
        await given_new_credentials(life, holder)
        assert len(life.clients) == 1
        if is_crossed:
            await runs_turn(life, holder, 2)
        else:
            holder.send(TurnOpenedFrame(seq=seq, turn=2))
            await holder.next(TurnDoneFrame, 2)
        await life.acted()
        assert len(life.clients) == 1
        life.claude.play(end_of_command())
        await until(lambda: len(life.clients) == 2)
        assert work_events(holder) == [(2, "background.started"), (2, "background.finished")]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_new_credentials_restart_claude_code_once_the_held_turn_is_refused() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        seq = await a_held_turn_left(life, holder, *background_command())
        await given_new_credentials(life, holder)
        assert len(life.clients) == 1
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await until(lambda: len(life.clients) == 2)
        assert stopped(life) == ["k"]
        assert work_events(holder) == []
        await runs_turn(life, holder, 2)


# --- A task of a refused turn ---------------------------------------------------------------


@pytest.mark.parametrize("has_ended", [False, True])
@asynchronous
async def test_what_a_refused_turn_runs_in_the_background_is_stopped(has_ended: bool) -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        await a_first_turn(life, holder)
        await has_read(
            life,
            *background_command(),
            *background_command("over", run_id="r2"),
            end_of_command("over", run_id="r2"),
            *background_command("later", run_id="r3", is_backgrounded=False),
            *([frames.result()] if has_ended else []),
        )
        seq = (await holder.next(EngineTurnFrame)).seq
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await until(lambda: stopped(life) == ["k"])
        life.claude.play(frames.task_updated("later", run_id="r3", patch={"is_backgrounded": True}))
        await until(lambda: stopped(life) == ["k", "later"])
        if not has_ended:
            life.claude.play(*background_command("new", run_id="r4"))
            await until(lambda: stopped(life) == ["k", "later", "new"])
            life.claude.play(frames.interrupted_result())
        await runs_turn(life, holder, 2)
        assert work_events(holder) == []


@pytest.mark.parametrize("is_crossed", [False, True])
@asynchronous
async def test_what_a_refused_agent_started_beside_the_next_turn_is_stopped_once_that_leaves(is_crossed: bool) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        agent = [frames.agent_call("a"), frames.task_started("agent", run_id="r1", tool_use_id="a")]
        first = await a_held_turn_left(life, holder, *agent)
        call = frames.agent_call("r-call", name="Bash", by="a")
        await has_read(life, frames.text_delta("the next"), call, background_command()[1], frames.result())
        holder.send(TurnOpenedFrame(seq=first, error="turn 1 ran since the event"))
        second = (await holder.next(EngineTurnFrame, 2)).seq
        await life.acted()
        assert stopped(life) == ["agent"]
        holder.send(turn_frame(2) if is_crossed else TurnOpenedFrame(seq=second, turn=2))
        await until(lambda: stopped(life) == ["agent", "k"])
        assert work_events(holder) == []


@asynchronous
async def test_an_agent_of_a_refused_turn_that_the_next_resumed_runs_on_under_that_ones_number() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        first = await a_held_turn_left(life, holder, *background_command())
        await has_read(
            life, frames.text_delta("the next"), end_of_command(), *background_command(run_id="again"), frames.result()
        )
        holder.send(TurnOpenedFrame(seq=first, error="turn 1 ran since the event"))
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame, 2)).seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
        await life.acted()
        assert stopped(life) == []
        assert life.engine._tasks.open_works() == {"again"}


@asynchronous
async def test_a_stop_claude_code_answers_with_an_error_is_the_engines_end() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.refuse("stop_task", "it does not stop")
        seq = await a_held_turn_left(life, holder, *background_command())
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        assert await holder.to_the_end() == FatalFrame(message="Exception: it does not stop")


async def a_stop_unanswered(life: Life, holder: Holder) -> None:
    """Have a refused turn's task asked to stop, which Claude Code does not answer."""
    Session(Path.cwd())
    holder.send(turn_frame(3))
    life.claude.play(frames.result(await life.next_message()))
    await holder.next(TurnDoneFrame)
    life.claude.hold("stop_task")
    seq = await a_held_turn_left(life, holder, *background_command())
    holder.send(TurnOpenedFrame(seq=seq, error="turn 3 ran since the event"))
    await until(lambda: stopped(life) == ["k"])


@asynchronous
async def test_a_stop_is_over_with_a_claude_code_that_is_restarted() -> None:
    async with a_life() as (life, holder):
        await a_stop_unanswered(life, holder)
        holder.send(credentials("c-2", model="two"))
        await until(lambda: len(life.clients) == 2)
        await life.acted()
        await runs_turn(life, holder, 4)


@asynchronous
async def test_a_stop_is_over_with_a_claude_code_a_rewind_ends() -> None:
    async with a_life() as (life, holder):
        await a_stop_unanswered(life, holder)
        holder.send(RewindFrame(id="rewind", turn=2))
        assert await holder.next(RewindResultFrame) == RewindResultFrame(id="rewind", files_restored=False)
        await life.acted()
        await runs_turn(life, holder, 2)


@asynchronous
async def test_a_stop_is_over_with_a_shutdown() -> None:
    async with a_life() as (life, holder):
        await a_stop_unanswered(life, holder)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)


def _exits_with_an_error(life: Life) -> None:
    life.claude.die(3)


def _exits(life: Life) -> None:
    life.claude.die(0)


def _writes_an_unreadable_line(life: Life) -> None:
    life.claude.write_unreadable_line()


@pytest.mark.parametrize(
    ("ends", "failure"),
    [
        (_exits_with_an_error, "ProcessError: Command failed with exit code 3"),
        (_exits, "RuntimeError: Claude Code ended by itself"),
        (_writes_an_unreadable_line, f"CLIJSONDecodeError: {UNREADABLE_LINE}"),
    ],
)
@asynchronous
async def test_a_stop_that_meets_the_engines_end_is_no_failure_of_its_own(
    caplog: pytest.LogCaptureFixture, ends: Callable[[Life], None], failure: str
) -> None:
    async with a_life() as (life, holder):
        await a_stop_unanswered(life, holder)
        ends(life)
        last = await holder.to_the_end()
        assert isinstance(last, FatalFrame)
        assert last.message.startswith(failure)
        assert "a further failure of the engine's" not in caplog.text


@asynchronous
async def test_a_task_refused_once_its_claude_code_is_gone_is_asked_nothing() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("by itself"), *background_command())
        seq = (await holder.next(EngineTurnFrame)).seq
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        holder.send(TurnOpenedFrame(seq=seq, error="turn 1 ran since the event"))
        await runs_turn(life, holder, 2)
        assert stopped(life) == []
