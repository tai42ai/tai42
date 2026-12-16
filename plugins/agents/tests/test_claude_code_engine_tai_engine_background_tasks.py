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
from ._engine_life import (
    CANCELLED,
    Holder,
    Life,
    a_first_turn,
    a_held_turn_left,
    a_life,
    answers_the_held_turn,
    credentials,
    has_read,
    runs_turn,
    sent,
    stopped,
)
from ._session_home import enter_session_home
from ._waits import until


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    enter_session_home(tmp_path, monkeypatch)


def work_events(holder: Holder) -> list[tuple[int, str, str]]:
    """Each event of a work's start or end, as its turn, its name and the work it tells of."""
    return [
        (frame.turn, frame.event.name, frame.event.data["work_id"])
        for frame in sent(holder, EventFrame)
        if frame.event.name.startswith("background.")
    ]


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


@pytest.mark.parametrize("is_refused", [False, True])
@asynchronous
async def test_the_end_of_an_earlier_claude_codes_task_is_no_works_beside_a_held_turn(
    is_refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("by itself"), end_with_no_run(), frames.result())
        await answers_the_held_turn(life, holder, is_refused=is_refused)
        assert work_events(holder) == []
        assert "a task an earlier Claude Code left running is over: done" in caplog.messages


@pytest.mark.parametrize("is_refused", [False, True])
@asynchronous
async def test_an_agents_words_of_no_known_run_beside_a_held_turn_are_no_part_of_it(
    is_refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(
            frames.text_delta("by itself"),
            frames.text_delta("an unknown agent speaks", parent_tool_use_id="t-unknown"),
            frames.result(),
        )
        await answers_the_held_turn(life, holder, is_refused=is_refused)
        told = [event for event in holder.events() if event[2] == "an unknown agent speaks"]
        logged = any(
            message.startswith("an agent of no open work wrote between turns") and "an unknown agent speaks" in message
            for message in caplog.messages
        )
        if is_refused:
            assert (told, logged) == ([], True)
        else:
            assert (told, logged) == ([(2, "message.delta", "an unknown agent speaks")], False)


@pytest.mark.parametrize("is_refused", [False, True])
@asynchronous
async def test_a_held_turns_own_words_are_told_on_it_or_dropped_with_it(
    is_refused: bool, caplog: pytest.LogCaptureFixture
) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("the held turn's own words"), frames.result())
        await answers_the_held_turn(life, holder, is_refused=is_refused)
        told = [event for event in holder.events() if event[2] == "the held turn's own words"]
        logged = [message for message in caplog.messages if "the held turn's own words" in message]
        assert (told, logged) == ([] if is_refused else [(2, "message.delta", "the held turn's own words")], [])


# --- A task of a held turn ------------------------------------------------------------------


def background_command(task_id: str = "k", *, run_id: str = "r", is_backgrounded: bool = True) -> list[frames.Frame]:
    """A command's call and start, its tool use named after its run."""
    start = frames.task_started(
        task_id, run_id=run_id, tool_use_id=f"{run_id}-call", task_type="local_bash", is_backgrounded=is_backgrounded
    )
    return [frames.agent_call(f"{run_id}-call", name="Bash"), start]


def background_agent(task_id: str, *, run_id: str, by: str | None = None) -> list[frames.Frame]:
    """An agent's call and start, its tool use named after its run; ``by`` the caller's own tool use."""
    return [
        frames.agent_call(f"{run_id}-call", by=by),
        frames.task_started(task_id, run_id=run_id, tool_use_id=f"{run_id}-call"),
    ]


def end_of_task(task_id: str = "k", *, run_id: str = "r") -> frames.Frame:
    return frames.task_notification(task_id, run_id=run_id, tool_use_id=f"{run_id}-call")


def calls_told(holder: Holder, call_id: str) -> list[tuple[int, object]]:
    """The turn and the work each ``tool.call`` of the call was written on."""
    return [
        (frame.turn, frame.work_id)
        for frame in sent(holder, EventFrame)
        if frame.event.name == "tool.call" and frame.event.data["call_id"] == call_id
    ]


async def given_new_credentials(life: Life, holder: Holder) -> None:
    holder.send(credentials("c-2", model="two"))
    await holder.taken("c-2")
    await life.acted()


@pytest.mark.parametrize("is_refused", [False, True])
@asynchronous
async def test_a_task_of_a_turn_backgrounded_beside_a_held_turn_is_told_on_its_work(is_refused: bool) -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(*background_command(is_backgrounded=False), frames.result(uuid))
        await holder.next(TurnDoneFrame)
        life.claude.play(
            frames.text_delta("by itself"),
            frames.task_updated("k", run_id="r", patch={"is_backgrounded": True}),
            frames.result(),
        )
        await answers_the_held_turn(life, holder, is_refused=is_refused)
        assert work_events(holder) == [(1, "background.started", "r")]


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
        life.claude.play(end_of_task())
        await until(lambda: len(life.clients) == 2)
        assert work_events(holder) == [(2, "background.started", "r"), (2, "background.finished", "r")]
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


@asynchronous
async def test_an_agents_words_read_beside_the_next_turn_are_told_on_its_work_before_its_end() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        first = await a_held_turn_left(life, holder, *background_agent("k", run_id="k1"))
        words = frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="k1-call")
        await has_read(life, frames.text_delta("the next"), words, frames.result())
        holder.send(TurnOpenedFrame(seq=first, turn=2))
        await holder.next(TurnDoneFrame, 2)
        await has_read(life, end_of_task("k", run_id="k1"))
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame, 2)).seq, turn=3))
        await holder.next(TurnDoneFrame, 3)
        assert calls_told(holder, "c") == [(2, "k1")]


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
            end_of_task("over", run_id="r2"),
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
async def test_what_a_refused_agent_started_beside_the_next_turn_is_stopped_with_it(is_crossed: bool) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        agent = [frames.agent_call("a"), frames.task_started("agent", run_id="r1", tool_use_id="a")]
        first = await a_held_turn_left(life, holder, *agent)
        call = frames.agent_call("r-call", name="Bash", by="a")
        await has_read(life, frames.text_delta("the next"), call, background_command()[1], frames.result())
        holder.send(TurnOpenedFrame(seq=first, error="turn 1 ran since the event"))
        second = (await holder.next(EngineTurnFrame, 2)).seq
        await life.acted()
        assert sorted(stopped(life)) == ["agent", "k"]
        if is_crossed:
            holder.send(turn_frame(2))
            life.claude.play(frames.result(await life.next_message()))
        else:
            holder.send(TurnOpenedFrame(seq=second, turn=2))
        await holder.next(TurnDoneFrame, 2)
        await life.acted()
        assert sorted(stopped(life)) == ["agent", "k"]
        assert work_events(holder) == []


@asynchronous
async def test_an_agent_of_a_refused_turn_that_the_next_resumed_runs_on_under_that_ones_number() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        first = await a_held_turn_left(life, holder, *background_command())
        await has_read(
            life, frames.text_delta("the next"), end_of_task(), *background_command(run_id="again"), frames.result()
        )
        holder.send(TurnOpenedFrame(seq=first, error="turn 1 ran since the event"))
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame, 2)).seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
        await life.acted()
        assert stopped(life) == []
        assert life.engine._tasks.open_works() == {"again"}


@asynchronous
async def test_what_a_numbered_turns_agent_started_beside_a_refused_turn_is_that_ones() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        first = await a_held_turn_left(life, holder, *background_agent("k", run_id="k1"))
        started_by_k = background_agent("n", run_id="n1", by="k1-call")
        await has_read(life, frames.text_delta("the next"), *started_by_k, frames.result())
        holder.send(TurnOpenedFrame(seq=first, turn=2))
        await holder.next(TurnDoneFrame, 2)
        await has_read(life, end_of_task("k", run_id="k1"))
        holder.send(
            TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame, 2)).seq, error="turn 2 ran since the event")
        )
        await until(lambda: not life.engine._drive.holds_engine_turn)
        await life.acted()
        assert stopped(life) == []
        await has_read(life, end_of_task("n", run_id="n1"))
        await until(lambda: len(work_events(holder)) == 4)
        assert work_events(holder) == [
            (2, "background.started", "k1"),
            (2, "background.started", "n1"),
            (2, "background.finished", "k1"),
            (2, "background.finished", "n1"),
        ]


@asynchronous
async def test_a_task_of_a_refused_turn_that_ended_beside_the_next_is_not_stopped() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        first = await a_held_turn_left(life, holder, *background_agent("k", run_id="k1"))
        await has_read(life, frames.text_delta("the next"), end_of_task("k", run_id="k1"), frames.result())
        holder.send(TurnOpenedFrame(seq=first, error="turn 1 ran since the event"))
        await holder.next(EngineTurnFrame, 2)
        await life.acted()
        assert stopped(life) == []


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
