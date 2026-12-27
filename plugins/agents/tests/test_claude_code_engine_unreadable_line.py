"""A line of Claude Code's the SDK cannot take, after which the SDK reads nothing more of that process."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, CLIJSONDecodeError
from tai42_kit.interactions import MediaIngestCapSettings

from tai42_agents.claude_code.engine.bridge_names import BRIDGE_SERVER_NAME
from tai42_agents.claude_code.engine.commands import WORKSPACE_VARIABLE
from tai42_agents.claude_code.engine.protocol import (
    CallFrame,
    DownFrame,
    EngineTurnFrame,
    EventFrame,
    FailFrame,
    FatalFrame,
    FiguresFrame,
    FrameError,
    InterruptFrame,
    RewindFrame,
    RewindResultFrame,
    TurnDoneFrame,
    TurnOpenedFrame,
)
from tai42_agents.claude_code.settings import ClaudeCodeSettings

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_process import BUFFER_BYTES, claude_process
from ._claude_sdk_fake import UNREADABLE_LINE, Connected, Disconnected, ScriptedClaude, unreadable_line
from ._claude_turn_engine import TurnEngine, turn_frame
from ._engine_home import start_frame
from ._engine_life import Holder, Life, a_first_turn, a_life, credentials, end_of, runs_turn, sent, stuck
from ._session_home import enter_session_home
from ._waits import let_run, until

#: An MCP server the first turn's end asks about.
CONNECTING = {"name": "s", "status": "pending"}

FATAL = f"CLIJSONDecodeError: {UNREADABLE_LINE}"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enter_session_home(tmp_path, monkeypatch)
    monkeypatch.setenv(WORKSPACE_VARIABLE, str(tmp_path))


def turns_failed(holder: Holder) -> list[int]:
    """The turn of each ``error`` event that fails its turn."""
    return [frame.turn for frame in sent(holder, EventFrame) if frame.event.data.get("fails_turn")]


def codes(holder: Holder) -> list[tuple[int, str]]:
    return [(frame.turn, frame.event.data["code"]) for frame in sent(holder, EventFrame) if frame.event.name == "error"]


async def assert_fatal(life: Life, holder: Holder) -> None:
    assert await holder.to_the_end() == FatalFrame(message=FATAL)
    with pytest.raises(CLIJSONDecodeError):
        await life.running
    assert life.disconnects() == 1


# --- On the SDK's own transport -------------------------------------------------------------


@asynchronous
async def test_a_line_past_the_buffer_fails_its_turn_and_the_next_runs_on_another_claude_code(tmp_path: Path) -> None:
    make_client, log = claude_process(tmp_path, writes_long_line_at="turn")
    async with a_life(make_client) as (life, holder):
        Path("engine.log").write_text("claude: warning: a long line\n")
        holder.send(turn_frame(1))
        await holder.next(TurnDoneFrame)
        error = f"Failed to decode JSON: JSON message exceeded maximum buffer size of {BUFFER_BYTES} bytes..."
        assert holder.events() == [(1, "error", f"{error}\nclaude: warning: a long line")]
        assert codes(holder) == [(1, "engine_result_error")]
        assert sent(holder, FiguresFrame) == []
        holder.send(turn_frame(2))
        await holder.next(TurnDoneFrame, 2)
        assert holder.events()[1:] == [(2, "message.final", "short")]
        assert not life.running.done()
        # The first process ended before the second began, which resumes its conversation.
        first, second = log.read_text().split("end\n")
        assert first == "start \nmessage\n"
        assert second == "start --resume=c0000000-0000-4000-8000-000000000001\nmessage\n"


@pytest.mark.parametrize("moment", ["connect", "connected"])
@asynchronous
async def test_a_line_past_the_buffer_as_a_turn_connects_fails_that_turn(
    tmp_path: Path, moment: Literal["connect", "connected"]
) -> None:
    make_client, log = claude_process(tmp_path, writes_long_line_at=moment)
    async with a_life(make_client) as (life, holder):
        holder.send(turn_frame(1))
        await holder.next(TurnDoneFrame)
        assert codes(holder) == [(1, "engine_result_error")]
        assert turns_failed(holder) == [1]
        holder.send(turn_frame(2))
        await holder.next(TurnDoneFrame, 2)
        assert [line.split()[0] for line in log.read_text().splitlines() if line != "message"] == [
            "start",
            "end",
            "start",
        ]
        assert holder.events()[1:] == [(2, "message.final", "short")]
        assert not life.running.done()


@asynchronous
async def test_a_line_with_the_largest_image_the_platform_takes_is_read(tmp_path: Path) -> None:
    image_bytes = MediaIngestCapSettings.model_fields["max_image_bytes"].default
    make_client, log = claude_process(
        tmp_path,
        writes_long_line_at="turn",
        line_bytes=4 * math.ceil(image_bytes / 3),
        buffer_bytes=ClaudeCodeSettings.model_fields["sdk_buffer_bytes"].default,
    )
    async with a_life(make_client) as (_, holder):
        holder.send(turn_frame(1))
        await holder.next(TurnDoneFrame)
        assert holder.events() == [(1, "message.final", "short")]
        assert log.read_text() == "start \nmessage\n"


# --- The turn it fails ----------------------------------------------------------------------


@asynchronous
async def test_what_was_read_before_the_line_stays_the_turns(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        engine.claude.play(frames.text_delta("half"))
        engine.claude.write_unreadable_line()
        await assert_turn_fails(engine)
        assert engine.log() == ["1 message.delta half", f"1 error {UNREADABLE_LINE}", "1 done"]


async def assert_turn_fails(engine: TurnEngine) -> None:
    """Read to the line, and fail the turn by it as the engine does."""
    reading = engine.tasks.pop(0)
    with pytest.raises(CLIJSONDecodeError) as raised:
        await reading
    assert await engine.drive.fail_turn(str(raised.value))


@asynchronous
async def test_no_turn_is_failed_where_none_runs(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        assert not await engine.drive.fail_turn("x")
        assert engine.log() == []


@asynchronous
async def test_a_turn_whose_frame_was_just_taken_is_failed_and_begins_no_second_time(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("held"))
        run = engine.drive.run_turn(turn_frame(2))
        assert await engine.drive.fail_turn("x")
        await run
        assert engine.log() == ["engine_turn None", "2 message.delta held", "2 error x", "2 done"]
        assert engine.reaches == []
        assert not engine.drive.runs_turn


@asynchronous
async def test_an_engines_turn_just_numbered_is_failed_and_begins_no_second_time(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("held"))
        run = engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[0].seq, turn=1))
        assert await engine.drive.fail_turn("x")
        await run
        assert engine.log() == ["engine_turn None", "1 message.delta held", "1 error x", "1 done None"]


@asynchronous
async def test_an_engines_turn_whose_result_was_held_is_not_failed(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.result(text="whole"))
        run = engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[0].seq, turn=1))
        assert not await engine.drive.fail_turn("x")
        await run
        assert engine.errors() == []
        assert engine.is_done(1)


@asynchronous
async def test_the_turn_behind_one_just_numbered_is_failed_and_asked_its_number(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.result(text="whole"), frames.text_delta("half"))
        run = engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[0].seq, turn=1))
        assert await engine.drive.fail_turn("x")
        await run
        assert len(engine.asked()) == 2
        await engine.open_engine_turn(2)
        assert engine.log()[-3:] == ["2 message.delta half", "2 error x", "2 done None"]


@asynchronous
async def test_a_turn_whose_connect_waits_is_failed_and_its_connect_ends(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        never = asyncio.Event()
        engine.connect = never.wait
        turn = engine.turn(1)
        await engine.until(lambda: engine.reaches != [])
        assert await engine.drive.fail_turn("x")
        await turn
        assert engine.log() == ["1 error x", "1 done"]


def _raise(*_: object) -> Any:
    raise OSError("no log")


@asynchronous
async def test_a_log_that_cannot_be_read_is_raised(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, with_log_tail=_raise).running() as engine:
        await engine.sent_turn(1)
        with pytest.raises(OSError, match=r"^no log$"):
            await engine.drive.fail_turn("x")


@asynchronous
async def test_what_a_turns_end_is_told_to_raises_once_the_turn_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        monkeypatch.setattr(engine.drive, "_on_quieter", _raise)
        with pytest.raises(OSError, match=r"^no log$"):
            await engine.drive.fail_turn("x")
        assert engine.is_done(1)


@asynchronous
async def test_what_the_end_of_a_turn_failed_before_its_number_raises_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("held"))
        assert await engine.drive.fail_turn("x")
        monkeypatch.setattr(engine.drive, "_on_quieter", _raise)
        with pytest.raises(OSError, match=r"^no log$"):
            await engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[0].seq, turn=1))
        assert engine.log() == ["engine_turn None", "1 message.delta held", "1 error x", "1 done None"]


@asynchronous
async def test_a_failing_cancelled_before_it_has_the_turn_leaves_it_open(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        async with engine.drive._one_at_a_time:
            failing = asyncio.create_task(engine.drive.fail_turn("x"))
            await let_run(3)
            failing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await failing
        assert engine.log() == []
        assert engine.drive.runs_turn


@pytest.mark.parametrize("is_numbered", [True, False])
@asynchronous
async def test_a_wait_for_what_was_received_ends_once_the_turn_is_failed(tmp_path: Path, is_numbered: bool) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        if is_numbered:
            await engine.sent_turn(1)
        else:
            await engine.read(frames.text_delta("held"))
        waiting = await _wait_behind_the_line(engine)
        assert await engine.drive.fail_turn("x")
        await end_of(waiting)


@asynchronous
async def test_a_wait_for_what_was_received_goes_on_where_no_turn_is_failed(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        waiting = await _wait_behind_the_line(engine)
        assert not await engine.drive.fail_turn("x")
        await let_run(5)
        assert not waiting.done()
        waiting.cancel()


async def _wait_behind_the_line(engine: TurnEngine) -> asyncio.Task[None]:
    """Wait for what was received where the line has ended the reading."""
    engine.claude.write_unreadable_line()
    with pytest.raises(CLIJSONDecodeError):
        await engine.tasks.pop(0)
    waiting = asyncio.create_task(engine.drive.read_received())
    await let_run(3)
    assert not waiting.done()
    return waiting


# --- The engine after it --------------------------------------------------------------------


@asynchronous
async def test_a_turn_sent_behind_the_failed_one_waits_for_its_claude_codes_end() -> None:
    may_end = asyncio.Event()

    class SlowlyEnding:
        """A client whose process ends once the test lets it."""

        def __init__(self, client: ClaudeSDKClient) -> None:
            self._client = client

        def __getattr__(self, name: str) -> Any:
            return getattr(self._client, name)

        async def disconnect(self) -> None:
            await may_end.wait()
            await self._client.disconnect()

    def make_client(claude: ScriptedClaude, options: ClaudeAgentOptions) -> Any:
        return SlowlyEnding(claude.client(options))

    async with a_life(make_client) as (life, holder):
        holder.send(turn_frame(1))
        await life.next_message()
        # A restart falls due in the turn: the failed one's process is ended once, all the same.
        holder.send(credentials("c-2", model="two"))
        await holder.taken("c-2")
        life.claude.write_unreadable_line()
        await holder.next(TurnDoneFrame)
        second = turn_frame(2)
        holder.send(second)
        await holder.taken(second.id)
        await let_run(20)
        assert len(life.clients) == 1
        may_end.set()
        life.claude.play(frames.result(await life.next_message()))
        await holder.next(TurnDoneFrame, 2)
        acts = [type(act) for act in life.claude.acts if isinstance(act, Connected | Disconnected)]
        assert acts == [Connected, Disconnected, Connected]
        assert life.clients[1].options.model == "two"
        assert codes(holder) == [(1, "engine_result_error")]


@asynchronous
async def test_an_engines_turn_is_failed_by_it_and_the_engine_lives_on() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.play(frames.text_delta("by itself"))
        asked = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=asked.seq, turn=2))
        await holder.until(lambda: (2, "message.delta", "by itself") in holder.events())
        life.claude.write_unreadable_line()
        assert (await holder.next(TurnDoneFrame, 2)).turn == 2
        assert codes(holder) == [(2, "engine_result_error")]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_after_it_a_refused_turn_that_still_ran_takes_nothing_of_the_next_turns() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        await _in_a_refused_turn(life, holder)
        holder.send(turn_frame(2))
        await life.next_message()
        life.claude.write_unreadable_line()
        assert (await holder.next(TurnDoneFrame, 2)).turn == 2
        holder.send(turn_frame(3))
        uuid = await life.next_message()
        life.claude.play(frames.text_delta("words of 3"))
        await holder.until(lambda: (3, "message.delta", "words of 3") in holder.events())
        assert await end_of(asyncio.create_task(life.engine._drive.turn_in_flight())) == 3
        life.claude.play(frames.result(uuid))
        assert (await holder.next(TurnDoneFrame, 3)).turn == 3
        assert codes(holder) == [(2, "engine_result_error")]


async def _failed_before_its_number(life: Life, holder: Holder) -> int:
    """Have the line end a turn of Claude Code's own that waits for its number: the ``seq`` it asked by."""
    await a_first_turn(life, holder)
    await _in_an_unnumbered_turn(life, holder)
    life.claude.write_unreadable_line()
    await until(lambda: life.disconnects() == 1)
    await life.acted()
    assert not life.running.done()
    assert codes(holder) == []
    return sent(holder, EngineTurnFrame)[0].seq


@asynchronous
async def test_a_turn_it_ends_before_its_number_has_its_words_and_the_error_under_it() -> None:
    async with a_life() as (life, holder):
        seq = await _failed_before_its_number(life, holder)
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        assert (await holder.next(TurnDoneFrame, 2)).turn == 2
        assert holder.events()[-2:] == [(2, "message.delta", "by itself"), (2, "error", UNREADABLE_LINE)]
        assert codes(holder) == [(2, "engine_result_error")]
        assert [frame.turn for frame in sent(holder, FiguresFrame)] == [1]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_a_turn_it_ends_before_its_refusal_is_dropped_with_the_error() -> None:
    async with a_life() as (life, holder):
        seq = await _failed_before_its_number(life, holder)
        holder.send(TurnOpenedFrame(seq=seq, error="no"))
        await runs_turn(life, holder, 2)
        assert holder.events() == [(1, "message.final", "done"), (2, "message.final", "done")]
        assert life.claude.requests == []


@asynchronous
async def test_a_turn_it_ends_lies_on_the_platform_turn_that_crosses_it_which_runs_on() -> None:
    async with a_life() as (life, holder):
        await _failed_before_its_number(life, holder)
        await runs_turn(life, holder, 2)
        assert holder.events()[-3:] == [
            (2, "message.delta", "by itself"),
            (2, "error", UNREADABLE_LINE),
            (2, "message.final", "done"),
        ]
        assert codes(holder) == [(2, "engine_result_error")]
        await runs_turn(life, holder, 3)


def a_command_started() -> frames.Frame:
    """The start of the work ``k``, whose output the engine reads at its end."""
    return frames.task_started("k", run_id="r", tool_use_id="a", task_type="local_bash")


async def _hold_reading(life: Life, output: Path) -> None:
    """Have the line come behind the end of the work ``k``, whose reading waits until the test writes ``output``."""
    os.mkfifo(output)
    end = frames.task_notification("k", run_id="r", tool_use_id="a", output_file=str(output), summary_is_report=False)
    life.claude.play(end)
    life.claude.write_unreadable_line()
    receiving = life.engine._drive._receiving
    assert receiving is not None
    await until(receiving.done)
    assert life.engine._drive._one_at_a_time.locked()


@asynchronous
async def test_a_timeout_that_waits_ahead_of_it_stops_the_turn_it_fails(tmp_path: Path) -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        life.claude.play(frames.agent_call("a"), a_command_started())
        await _hold_reading(life, tmp_path / "output")
        let_pass(start_frame().turn_timeout_seconds)
        await let_run(20)
        (tmp_path / "output").write_text("")
        await holder.next(TurnDoneFrame)
        assert codes(holder) == [(1, "turn_timeout"), (1, "engine_result_error")]
        await runs_turn(life, holder, 2)


@asynchronous
async def test_a_refusal_that_waits_ahead_of_it_ends_with_the_turn_behind_it(tmp_path: Path) -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        await _a_first_turn_with_work(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        await _hold_reading(life, tmp_path / "output")
        second = turn_frame(2)
        holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, error="no"), second)
        await holder.taken(second.id)
        (tmp_path / "output").write_text("")
        assert (await holder.next(TurnDoneFrame, 2)).turn == 2
        assert codes(holder) == [(2, "engine_result_error")]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_a_stop_that_waits_ahead_of_it_is_over_with_the_turn_it_fails(tmp_path: Path) -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        life.claude.play(frames.agent_call("a"), a_command_started())
        await _hold_reading(life, tmp_path / "output")
        holder.send(InterruptFrame(id="stop", turn=1))
        await holder.taken("stop")
        (tmp_path / "output").write_text("")
        await holder.next(TurnDoneFrame)
        assert codes(holder) == [(1, "engine_result_error")]
        await life.acted()
        await runs_turn(life, holder, 2)


async def _a_first_turn_with_work(life: Life, holder: Holder, *first: frames.Frame) -> None:
    """Have the work ``k`` open, by a turn that ended; ``first`` is played before its call."""
    holder.send(turn_frame(1))
    uuid = await life.next_message()
    start = a_command_started()
    life.claude.play(*first, frames.agent_call("a"), start, frames.result(uuid))
    await holder.next(TurnDoneFrame)


@asynchronous
async def test_a_rewind_that_waits_ahead_of_it_is_refused_for_the_turn_it_fails(tmp_path: Path) -> None:
    async with a_life() as (life, holder):
        await _a_first_turn_with_work(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        await _hold_reading(life, tmp_path / "output")
        holder.send(RewindFrame(id="rewind", turn=1))
        await until(lambda: life.engine._acts)
        await let_run(5)
        (tmp_path / "output").write_text("")
        error = (await holder.next(RewindResultFrame)).error
        assert isinstance(error, FrameError)
        assert error.message == "the engine is running a turn of its own: rewind once it ends"
        holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
        assert codes(holder) == [(2, "engine_result_error")]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_a_turn_numbered_ahead_of_it_asks_nothing_and_the_one_behind_is_failed(tmp_path: Path) -> None:
    async with a_life() as (life, holder):
        life.claude.answer("mcp_status", {"mcpServers": [CONNECTING]})
        await _a_first_turn_with_work(life, holder, frames.init(CONNECTING))
        life.claude.play(frames.result(text="whole"))
        await holder.next(EngineTurnFrame)
        life.claude.play(frames.text_delta("half"))
        await _hold_reading(life, tmp_path / "output")
        holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, turn=2))
        await until(lambda: life.engine._drive.open_turn == 2)
        await let_run(5)
        (tmp_path / "output").write_text("")
        await holder.next(TurnDoneFrame, 2)
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame, 2)).seq, turn=3))
        await holder.next(TurnDoneFrame, 3)
        assert codes(holder) == [(3, "engine_result_error")]
        assert life.claude.requests == [{"subtype": "mcp_status"}]
        await runs_turn(life, holder, 4)


@asynchronous
async def test_a_servers_question_it_cuts_ends_its_turn_alone_and_the_one_behind_is_failed() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("mcp_status")
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(frames.init(CONNECTING), frames.result(uuid))
        await life.requested()
        life.claude.play(frames.text_delta("half"))
        life.claude.write_unreadable_line()
        await holder.next(TurnDoneFrame)
        holder.send(TurnOpenedFrame(seq=(await holder.next(EngineTurnFrame)).seq, turn=2))
        await holder.next(TurnDoneFrame, 2)
        assert holder.events()[-2:] == [(2, "message.delta", "half"), (2, "error", UNREADABLE_LINE)]
        assert codes(holder) == [(2, "engine_result_error")]
        await runs_turn(life, holder, 3)


@asynchronous
async def test_a_call_of_the_turn_it_fails_is_made_on_no_later_turn() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        calling = asyncio.create_task(life.claude.call_tool(BRIDGE_SERVER_NAME, "t", {}, tool_use_id="u"))
        await let_run(50)
        assert not calling.done()
        life.claude.write_unreadable_line()
        with pytest.raises(ConnectionError):
            await end_of(calling)
        await runs_turn(life, holder, 2)
        await let_run(50)
        assert sent(holder, CallFrame) == []


@pytest.mark.parametrize("is_answered_first", [True, False])
@asynchronous
async def test_a_stopped_turn_is_failed_by_it_and_its_stop_is_over(is_answered_first: bool) -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        holder.send(InterruptFrame(id="stop", turn=1))
        await life.requested()
        if is_answered_first:
            life.claude.answer("interrupt", {"cancelled": []})
            await life.acted_but_for_turn()
        life.claude.write_unreadable_line()
        await holder.next(TurnDoneFrame)
        assert codes(holder) == [(1, "engine_result_error")]
        await life.acted()
        await runs_turn(life, holder, 2)


@asynchronous
async def test_a_turn_past_its_time_names_both() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        holder.send(turn_frame(1))
        await life.next_message()
        let_pass(start_frame().turn_timeout_seconds)
        await life.requested()
        life.claude.write_unreadable_line()
        await holder.next(TurnDoneFrame)
        assert codes(holder) == [(1, "turn_timeout"), (1, "engine_result_error")]
        await runs_turn(life, holder, 2)


@asynchronous
async def test_a_disconnect_that_fails_after_it_is_the_engines_end() -> None:
    async with a_life(stuck) as (life, holder):
        holder.send(turn_frame(1))
        await life.next_message()
        life.claude.write_unreadable_line()
        assert await holder.to_the_end() == FatalFrame(message="OSError: it does not end")
        assert codes(holder) == [(1, "engine_result_error")]
        assert len(sent(holder, TurnDoneFrame)) == 1


# --- What only the engine's end can tell ----------------------------------------------------


@asynchronous
async def test_with_work_open_the_turn_is_failed_and_the_engine_ends() -> None:
    async with a_life() as (life, holder):
        holder.send(turn_frame(1))
        await life.next_message()
        life.claude.play(frames.agent_call("a"), frames.task_started("k", run_id="r", tool_use_id="a"))
        await holder.until(lambda: any(frame.event.name == "background.started" for frame in sent(holder, EventFrame)))
        life.claude.write_unreadable_line()
        await assert_fatal(life, holder)
        assert codes(holder) == [(1, "engine_result_error")]
        assert [frame.turn for frame in sent(holder, TurnDoneFrame)] == [1]


@pytest.fixture
def engine_log(_home: None) -> Iterator[Path]:
    """The file the engine's log lines go to, as they do where the daemon's stderr is that file."""
    log = Path("engine.log")
    handler = logging.FileHandler(log)
    logging.getLogger().addHandler(handler)
    try:
        yield log
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()


@pytest.mark.parametrize("is_engines", [False, True])
@asynchronous
async def test_with_work_open_the_engines_end_tells_claude_codes_last_words(engine_log: Path, is_engines: bool) -> None:
    async with a_life() as (life, holder):
        await _a_first_turn_with_work(life, holder)
        if is_engines:
            await _in_an_unnumbered_turn(life, holder)
            holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, turn=2))
            await holder.until(lambda: (2, "message.delta", "by itself") in holder.events())
        else:
            holder.send(turn_frame(2))
            await life.next_message()
        with engine_log.open("a") as log:
            log.write("claude: its last words\n")
        life.claude.write_unreadable_line()
        last = await holder.to_the_end()
        sdks_line = f"Fatal error in message reader: {UNREADABLE_LINE}"
        assert last == FatalFrame(message=f"{FATAL}\nclaude: its last words\n{sdks_line}")


def _numbered(seq: int, turn: int) -> DownFrame:
    return TurnOpenedFrame(seq=seq, turn=turn)


def _refused(seq: int, turn: int) -> DownFrame:
    return TurnOpenedFrame(seq=seq, error="no")


def _crossed(seq: int, turn: int) -> DownFrame:
    return turn_frame(turn)


@pytest.mark.parametrize("leave", [_numbered, _refused, _crossed])
@asynchronous
async def test_with_work_open_a_held_turn_is_told_before_the_engine_ends(
    leave: Callable[[int, int], DownFrame],
) -> None:
    async with a_life() as (life, holder):
        await _a_first_turn_with_work(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        await life.acted()
        assert not life.running.done()
        holder.send(leave(sent(holder, EngineTurnFrame)[0].seq, 2))
        await assert_fatal(life, holder)
        told = [] if leave is _refused else [(2, "message.delta", "by itself"), (2, "error", UNREADABLE_LINE)]
        assert [event for event in holder.events() if event[0] == 2] == told


async def _work_of_an_ended_turn(life: Life, holder: Holder) -> int:
    """Have a turn of Claude Code's own held whole, the work ``k`` started in it: the ``seq`` it asked by."""
    await a_first_turn(life, holder)
    start = frames.task_started("k", run_id="r", tool_use_id="a")
    life.claude.play(frames.agent_call("a"), start, frames.result(text="whole"))
    return (await holder.next(EngineTurnFrame)).seq


@pytest.mark.parametrize("leave", [_numbered, _refused, _crossed])
@asynchronous
async def test_the_work_of_a_turn_held_ahead_of_the_failed_one_ends_the_engine_behind_both(
    leave: Callable[[int, int], DownFrame],
) -> None:
    async with a_life() as (life, holder):
        seq = await _work_of_an_ended_turn(life, holder)
        life.claude.play(frames.text_delta("half"))
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        second = await holder.next(EngineTurnFrame, 2)
        await life.acted()
        assert not life.running.done()
        holder.send(leave(second.seq, 3))
        await assert_fatal(life, holder)
        started = [frame.turn for frame in sent(holder, EventFrame) if frame.event.name == "background.started"]
        assert started == [2]
        assert codes(holder) == ([] if leave is _refused else [(3, "engine_result_error")])


@asynchronous
async def test_a_work_whose_end_the_failed_turn_holds_is_told_finished_and_the_engine_lives_on() -> None:
    async with a_life() as (life, holder):
        seq = await _work_of_an_ended_turn(life, holder)
        life.claude.play(
            frames.text_delta("half"),
            frames.task_notification("k", run_id="r", tool_use_id="a"),
        )
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        second = await holder.next(EngineTurnFrame, 2)
        await life.acted()
        holder.send(TurnOpenedFrame(seq=second.seq, turn=3))
        await holder.next(TurnDoneFrame, 3)
        assert _finished(holder) == [2]
        await runs_turn(life, holder, 4)


@asynchronous
async def test_a_work_whose_end_the_failed_turn_holds_is_told_finished_though_that_turn_is_refused() -> None:
    async with a_life() as (life, holder):
        seq = await _work_of_an_ended_turn(life, holder)
        life.claude.play(
            frames.text_delta("half"),
            frames.task_notification("k", run_id="r", tool_use_id="a"),
        )
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        holder.send(TurnOpenedFrame(seq=seq, turn=2))
        second = await holder.next(EngineTurnFrame, 2)
        holder.send(TurnOpenedFrame(seq=second.seq, error="no"))
        await holder.until(lambda: _finished(holder) == [2])
        assert codes(holder) == []
        await runs_turn(life, holder, 3)


def _finished(holder: Holder) -> list[int]:
    """The turn of each work told as finished."""
    return [frame.turn for frame in sent(holder, EventFrame) if frame.event.name == "background.finished"]


@pytest.mark.parametrize("is_crossed", [False, True])
@asynchronous
async def test_the_work_of_a_turn_failed_before_its_number_ends_the_engine_once_it_is_told(is_crossed: bool) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        life.claude.play(frames.agent_call("a"), frames.task_started("k", run_id="r", tool_use_id="a"))
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        seq = sent(holder, EngineTurnFrame)[0].seq
        holder.send(turn_frame(2) if is_crossed else TurnOpenedFrame(seq=seq, turn=2))
        await assert_fatal(life, holder)
        told = [frame.event.name for frame in sent(holder, EventFrame) if frame.turn == 2]
        assert told[-2:] == ["background.started", "error"]
        assert codes(holder) == [(2, "engine_result_error")]
        assert [frame.turn for frame in sent(holder, TurnDoneFrame)] == ([1] if is_crossed else [1, 2])


@asynchronous
async def test_the_work_of_a_turn_failed_and_refused_ends_nothing() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        await _in_an_unnumbered_turn(life, holder)
        life.claude.play(frames.agent_call("a"), frames.task_started("k", run_id="r", tool_use_id="a"))
        life.claude.write_unreadable_line()
        await until(lambda: life.disconnects() == 1)
        holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, error="no"))
        await runs_turn(life, holder, 2)
        assert codes(holder) == []


@asynchronous
async def test_right_behind_a_result_it_ends_the_engine_whatever_was_asked() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("mcp_status")
        holder.send(turn_frame(1))
        uuid = await life.next_message()
        life.claude.play(frames.init(CONNECTING), frames.result(uuid))
        life.claude.write_unreadable_line()
        await assert_fatal(life, holder)
        assert codes(holder) == []
        assert [frame.turn for frame in sent(holder, TurnDoneFrame)] == [1]


async def _in_no_turn(life: Life, holder: Holder) -> None:
    """Leave the engine idle."""


async def _in_an_unnumbered_turn(life: Life, holder: Holder) -> None:
    life.claude.play(frames.text_delta("by itself"))
    await holder.next(EngineTurnFrame)


async def _in_a_refused_turn(life: Life, holder: Holder) -> None:
    life.claude.hold("interrupt")
    await _in_an_unnumbered_turn(life, holder)
    holder.send(TurnOpenedFrame(seq=sent(holder, EngineTurnFrame)[0].seq, error="no"))
    await life.requested()


@pytest.mark.parametrize("bring", [_in_no_turn, _in_a_refused_turn])
@asynchronous
async def test_where_no_turn_it_can_fail_runs_it_is_the_engines_end(bring: Callable[[Life, Holder], Any]) -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        await bring(life, holder)
        life.claude.write_unreadable_line()
        await assert_fatal(life, holder)
        assert codes(holder) == []


# --- A connect that meets it ----------------------------------------------------------------


@asynchronous
async def test_a_connect_between_turns_that_meets_it_is_told_on_the_next_turn_which_connects_again() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.refuse_connect(unreadable_line())
        holder.send(credentials("c-2", model="two"))
        await until(lambda: len(life.clients) == 2)
        await life.acted()
        assert codes(holder) == []
        await runs_turn(life, holder, 2)
        assert codes(holder) == [(2, "engine_result_error")]
        assert turns_failed(holder) == []
        assert len(life.clients) == 3
        assert sent(holder, FailFrame) == []


@asynchronous
async def test_a_log_that_cannot_be_read_at_such_a_connect_is_the_engines_end() -> None:
    async with a_life() as (life, holder):
        Path("engine.log").unlink()
        Path("engine.log").mkdir()
        life.claude.refuse_connect(unreadable_line())
        holder.send(turn_frame(1))
        await asyncio.wait({life.running})
        assert isinstance(life.running.exception(), IsADirectoryError)
