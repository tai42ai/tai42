"""A platform turn from its ``turn`` frame to its end: its message, its window, its stop and its time."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from claude_agent_sdk import ProcessError

from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import ABSENT, Attachment

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_sdk_fake import PATIENCE_SECONDS, Queried
from ._claude_turn_engine import TurnEngine, cost_states, turn_frame
from ._waits import let_run

STOP = {"subtype": "interrupt", "cancel_queued": True}
TIMED_OUT = "the turn ran longer than TAI_AGENTS_CLAUDE_TURN_TIMEOUT_SECONDS ({}); it was stopped"


# --- The turn and its end -------------------------------------------------------------------


@asynchronous
async def test_a_turn_is_everything_up_to_the_result_that_took_its_message_in(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(7)
        await engine.read(
            frames.echo(uuid, "hello"),
            frames.text_delta("hi"),
            frames.assistant(frames.tool_use("c", "Bash", {}), uuids=[uuid]),
            frames.tool_result("c", "ok"),
            frames.result(uuid, text="done", total_cost_usd=0.5, input_tokens=5, output_tokens=2),
        )
        assert engine.log() == [
            "7 message.delta hi",
            "7 tool.call c",
            "7 tool.result c",
            "7 message.final done",
            "7 figures 5 2 0.5",
            "7 done",
        ]
        assert not engine.drive.runs_turn
        assert engine.ledger.read().first_message(7) == uuid


@asynchronous
async def test_the_message_holds_the_input_and_the_reach_is_the_connects(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.turn(1, "look", Attachment(path="a.pdf", media_type="application/pdf", kind="document"))
        message = (await engine.claude.next(Queried)).message
        text = f"look\nAttached file: {tmp_path}/a.pdf (application/pdf)"
        assert message["message"]["content"] == [{"type": "text", "text": text}]
        assert engine.reaches == [[]]


@asynchronous
async def test_a_result_that_does_not_list_the_message_ends_nothing(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.result(text="before", total_cost_usd=1.0))
        assert engine.drive.runs_turn
        await engine.read(frames.result("other", uuid, "last", text="mine", total_cost_usd=1.5))
        assert engine.log() == [
            "1 message.final before",
            "1 figures 5 2 1.0",
            "1 message.final mine",
            "1 figures 5 2 0.5",
            "1 done",
        ]


@asynchronous
async def test_an_error_result_carries_the_logs_last_lines_and_a_bound_does_not(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, with_log_tail=lambda text: f"{text}\nthe log").running() as engine:
        await engine.sent_turn(1)
        await engine.read(
            frames.error_result(subtype="error_during_execution", errors=["x"]),
            frames.error_result(subtype="error_max_turns", errors=["x"]),
        )
        errors = [line for line in engine.log() if "error" in line]
        assert errors == ["1 error x\nthe log", "1 error the turn ended at its bound: error_max_turns"]


@asynchronous
async def test_a_log_that_cannot_be_read_ends_the_reading(tmp_path: Path) -> None:
    def fail(text: str) -> str:
        raise OSError("no log")

    async def run() -> None:
        async with TurnEngine(tmp_path, with_log_tail=fail).running() as engine:
            await engine.sent_turn(1)
            await engine.read(frames.error_result(subtype="error_during_execution", errors=["x"]))

    with pytest.raises(OSError, match=r"^no log$"):
        await run()


@asynchronous
async def test_an_older_results_one_uuid_ends_the_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.result() | {"user_message_uuid": uuid})
        assert engine.is_done(1)


@asynchronous
async def test_an_error_result_writes_its_error_before_its_figures(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.error_result(uuid, subtype="error_max_turns", errors=["x"], total_cost_usd=0.1))
        assert engine.log() == [
            "1 error the turn ended at its bound: error_max_turns",
            "1 figures 0 0 0.1",
            "1 done",
        ]


@asynchronous
async def test_a_turn_is_open_from_its_frame_before_any_of_it_runs(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        run = engine.drive.run_turn(turn_frame(3))
        assert engine.drive.open_turn == 3
        assert engine.drive.runs_turn
        run.close()


@asynchronous
async def test_a_turn_that_comes_while_one_runs_is_raised(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        with pytest.raises(RuntimeError, match=r"^turn 2 came while turn 1 runs$"):
            await engine.drive.run_turn(turn_frame(2))


@asynchronous
async def test_the_turn_is_open_until_its_end_is_acknowledged(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        assert engine.drive.open_turn is None
        uuid = await engine.sent_turn(1)
        await engine.read(frames.result(uuid))
        assert engine.drive.open_turn == 1
        engine.drive.acknowledge_turn_done(9)
        assert engine.drive.open_turn == 1
        engine.drive.acknowledge_turn_done(1)
        assert engine.drive.open_turn is None


@asynchronous
async def test_an_act_waits_for_the_turns_number(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        waiting = asyncio.create_task(engine.drive.turn_in_flight())
        await engine.read()
        assert not waiting.done()
        await engine.sent_turn(4)
        assert await waiting == 4


@asynchronous
async def test_an_act_between_two_turns_waits_for_the_second_ones_number(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.result(await engine.sent_turn(1)))
        waiting = asyncio.create_task(engine.drive.turn_in_flight())
        await engine.read()
        assert not waiting.done()
        await engine.sent_turn(2)
        assert await waiting == 2


@asynchronous
async def test_what_was_received_is_read_once_every_message_before_is(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        may_read = engine.work.may_read = asyncio.Event()
        uuid = await engine.sent_turn(1)
        engine.claude.play(frames.task_updated("k", run_id="r", patch={}), frames.result(uuid))
        await engine.until(lambda: engine.work.read_in != [])
        received = asyncio.create_task(engine.drive.read_received())
        acting = asyncio.create_task(engine.drive.turn_in_flight())
        await let_run(5)
        assert not received.done()
        assert not acting.done()
        may_read.set()
        await received
        assert engine.is_done(1)
        await engine.sent_turn(2)
        assert await acting == 2


@asynchronous
async def test_nothing_is_received_before_a_subprocess_is_read_nor_once_it_is_released(tmp_path: Path) -> None:
    engine = TurnEngine(tmp_path)
    await engine.drive.read_received()
    async with engine.running():
        await engine.read()
        engine.drive.release_subprocess()
        await engine.drive.read_received()


@asynchronous
async def test_what_comes_once_the_reading_ended_is_read_no_more(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        (reading, *_) = engine.tasks
        engine.claude.die(exit_code=0)
        await engine.until(reading.done)
        acting = asyncio.create_task(engine.drive.turn_in_flight())
        await let_run(5)
        assert not acting.done()
        acting.cancel()


@asynchronous
async def test_a_turn_without_a_subprocess_ends_with_its_message_unsent(tmp_path: Path) -> None:
    async def refuse() -> bool:
        engine.drive.report_error(ErrorCode.RESUME_FAILED, "no such conversation")
        return False

    async with TurnEngine(tmp_path).running() as engine:
        engine.connect = refuse
        await engine.turn(1)
        assert engine.log() == ["1 error no such conversation", "1 done"]
        assert engine.ledger.read().lines == ()


@asynchronous
async def test_what_the_connect_raises_is_raised(tmp_path: Path) -> None:
    async def fail() -> bool:
        raise OSError("no space left")

    async with TurnEngine(tmp_path).running() as engine:
        engine.connect = fail
        with pytest.raises(OSError, match=r"^no space left$"):
            await engine.drive.run_turn(turn_frame(1))


@asynchronous
async def test_the_streams_end_is_raised_once_everything_before_it_was_read(tmp_path: Path) -> None:
    engine = TurnEngine(tmp_path)

    async def run() -> None:
        async with engine.running():
            uuid = await engine.sent_turn(1)
            engine.claude.play(*[frames.text_delta("a")] * 150, frames.result(uuid))
            engine.claude.die(3)
            await engine.until(lambda: False)

    with pytest.raises(ProcessError, match=r"exit code 3"):
        await run()
    assert engine.is_done(1)
    assert engine.log().count("1 message.delta a") == 150


@pytest.mark.parametrize("exit_code", [0, 3])
@asynchronous
async def test_a_servers_question_a_lost_process_leaves_unanswered_ends_with_it(tmp_path: Path, exit_code: int) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("mcp_status")
        uuid = await engine.sent_turn(1)
        engine.claude.play(frames.init({"name": "a", "status": "pending"}), frames.result(uuid))
        await engine.until(lambda: engine.claude.requests != [])
        engine.claude.die(exit_code)
        reading = engine.tasks.pop(0)
        await asyncio.wait({reading}, timeout=PATIENCE_SECONDS)
        assert isinstance(reading.exception(), ProcessError if exit_code else type(None))
        assert engine.is_done(1)


@asynchronous
async def test_a_servers_question_claude_code_never_answers_is_raised_behind_the_turns_end(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.never_answer("mcp_status")
        uuid = await engine.sent_turn(1)
        engine.claude.play(frames.init({"name": "a", "status": "pending"}), frames.result(uuid))
        with pytest.raises(Exception, match=r"^Control request timeout: mcp_status$"):
            await engine.tasks.pop(0)
        assert engine.is_done(1)


@asynchronous
async def test_a_cut_turn_ends_with_what_was_read_of_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.drive.end_cut_turn()
        await engine.sent_turn(1)
        await engine.read(frames.text_delta("half"))
        engine.drive.release_subprocess()
        await engine.drive.end_cut_turn()
        assert engine.log() == ["1 message.delta half", "1 done"]


@asynchronous
async def test_a_cut_turns_connect_is_cancelled(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.connect = _wait_for_ever
        turn = engine.turn(1)
        await engine.until(lambda: engine.reaches != [])
        await engine.drive.end_cut_turn()
        await turn
        assert engine.log() == ["1 done"]


async def _wait_for_ever() -> bool:
    await asyncio.Event().wait()
    return True


# --- What the engine says of itself ---------------------------------------------------------


@asynchronous
async def test_the_costs_count_from_the_resumed_transcript_and_from_zero_after_a_reset(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, transcript=list(cost_states(2.0))).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(
            frames.result(total_cost_usd=2.5),
            frames.conversation_reset("new"),
            frames.init() | {"session_id": "new"},
            frames.result(uuid, total_cost_usd=0.25),
        )
        assert [line for line in engine.log() if "figures" in line] == ["1 figures 5 2 0.5", "1 figures 5 2 0.25"]


@asynchronous
async def test_every_message_is_handed_on_once_as_it_is_read(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.conversation_reset("new"), frames.init(), frames.text_delta("a"), frames.result())
        names = [type(message).__name__ for message in engine.messages]
        assert names == ["ConversationResetMessage", "SystemMessage", "StreamEvent", "ResultMessage", "SystemMessage"]


@asynchronous
async def test_what_a_message_is_handed_to_raises_before_anything_comes_of_the_message(tmp_path: Path) -> None:
    def fail(message: object) -> None:
        raise OSError("no space left")

    engine = TurnEngine(tmp_path, on_message=fail)
    with pytest.raises(OSError, match=r"^no space left$"):
        async with engine.running():
            await engine.read(frames.text_delta("a"))
    assert engine.log() == []


@asynchronous
async def test_a_failed_server_is_the_running_turns_error(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        await engine.read(frames.init({"name": "a", "status": "failed"}))
        assert engine.log() == ["1 error the engine's MCP server a is failed"]


@asynchronous
async def test_an_error_between_turns_is_written_first_on_the_next(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.drive.report_error(ErrorCode.REMOTE_CONTROL_REFUSED, "no terminal")
        await engine.read(frames.init({"name": "a", "status": "failed"}), frames.echo("theirs", "go"))
        uuid = await engine.sent_turn(1)
        await engine.read(frames.text_delta("hi"), frames.result(uuid))
        assert engine.log()[:4] == [
            "engine_turn unattributed",
            "1 error no terminal",
            "1 error the engine's MCP server a is failed",
            "1 message.delta hi",
        ]
        second = await engine.sent_turn(2)
        await engine.read(frames.result(second, text=""))
        assert engine.log()[-2:] == ["2 figures 5 2 0.0", "2 done"]


@asynchronous
async def test_a_server_still_connecting_is_asked_for_at_the_turns_own_result(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("mcp_status")
        uuid = await engine.sent_turn(1)
        await engine.read(frames.init({"name": "a", "status": "pending"}), frames.result())
        assert engine.claude.requests == []
        engine.claude.play(
            frames.error_result(uuid, subtype="error_max_turns", errors=[]),
            # More than the SDK keeps unread, so the answer arrives only where the stream is still read.
            *[frames.bridge_state("ready", detail="")] * 200,
        )
        await engine.until(lambda: engine.claude.requests != [])
        engine.claude.answer("mcp_status", {"mcpServers": [{"name": "a", "status": "failed", "error": "gone"}]})
        await engine.until(lambda: engine.is_done(1))
        assert engine.log()[-4:] == [
            "1 error the turn ended at its bound: error_max_turns",
            "1 error the engine's MCP server a is failed: gone",
            "1 figures 0 0 None",
            "1 done",
        ]


@asynchronous
async def test_a_turns_end_the_idle_state_and_a_works_end_are_told(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        assert engine.drive.is_idle
        uuid = await engine.sent_turn(1)
        await engine.read(frames.state_changed("running"), frames.task_started("k", run_id="r", tool_use_id="t"))
        assert engine.quieter == 0
        await engine.read(frames.result(uuid))
        assert engine.quieter == 1
        assert not engine.drive.is_idle
        engine.claude.play(frames.state_changed("idle"))
        await engine.until(lambda: engine.drive.is_idle)
        assert engine.quieter == 2
        await engine.read(frames.task_notification("k", run_id="r", tool_use_id="t"))
        assert engine.quieter == 3


@asynchronous
async def test_a_subprocesss_word_of_its_state_ends_with_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.state_changed("running"))
        assert not engine.drive.is_idle
        engine.drive.release_subprocess()
        assert engine.drive.is_idle


# --- Background work ------------------------------------------------------------------------


@asynchronous
async def test_an_agents_messages_are_its_open_works_after_the_turn_too(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.result(uuid, text=""),
            frames.tool_result("c", "ok", parent_tool_use_id="t"),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
        )
        assert engine.log() == [
            "1 background.started r",
            "1/r tool.call c",
            "1 figures 5 2 0.00012",
            "1 done",
            "1/r tool.result c",
            "1/r tool.call u",
            "1/r background.started s",
            "1/r background.finished r",
        ]


@asynchronous
async def test_an_agent_the_turn_waits_for_writes_on_the_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t", is_backgrounded=False),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k", is_backgrounded=False),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.task_updated("k", run_id="r", patch={"status": "completed"}),
        )
        assert engine.log() == ["1 tool.call u", "1 tool.call c"]
        assert engine.work.read_in == [("task_started", "k", 1), ("task_started", "n", 1), ("task_updated", "k", 1)]


@asynchronous
async def test_an_agent_of_no_open_work_begins_no_turn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.task_updated("k", run_id="r", patch={}),
        )
        assert engine.log() == []
        assert engine.work.read_in == [("task_updated", "k", None)]
        assert "an agent of no open work wrote between turns: EngineEvent(name='tool.call'" in caplog.text


# --- The stop -------------------------------------------------------------------------------


@asynchronous
async def test_a_stopped_turn_ends_at_the_result_that_lists_its_message(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"still_queued": [], "cancelled": []})
        uuid = await engine.sent_turn(1)
        engine.interrupt(1)
        await engine.until(lambda: engine.interrupts_answered == 1)
        await engine.read(frames.result(text="another's"))
        assert engine.claude.requests == [STOP]
        assert engine.drive.runs_turn
        await engine.read(frames.interrupted_note(), frames.interrupted_result(uuid))
        assert engine.log()[-1] == "1 done"


@asynchronous
async def test_a_stopped_turns_aborted_result_makes_no_error(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        await engine.interrupt(1)
        await engine.read(frames.interrupted_result(uuid))
        assert engine.errors() == []
        assert engine.log()[-1] == "1 done"


@asynchronous
async def test_a_stopped_turns_mid_turn_result_makes_no_error(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        await engine.interrupt(1)
        await engine.read(frames.interrupted_result("the engine's"))
        assert engine.log() == ["1 figures 0 0 0.0"]
        await engine.read(frames.interrupted_result(uuid))
        assert engine.errors() == []
        assert engine.log()[-1] == "1 done"


@asynchronous
async def test_a_stop_that_met_a_bound_is_named_by_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        await engine.interrupt(1)
        bound = frames.error_result(uuid, subtype="error_max_turns", errors=["Reached"], terminal_reason="max_turns")
        await engine.read(bound)
        assert engine.errors() == [(1, ErrorCode.TURN_BOUND.value)]


@pytest.mark.parametrize("terminal_reason", ["api_error", None])
@asynchronous
async def test_a_stop_that_landed_on_a_failure_writes_its_error(tmp_path: Path, terminal_reason: str | None) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        await engine.interrupt(1)
        failed = frames.error_result(
            uuid, subtype="error_during_execution", errors=["API Error: 500"], terminal_reason=terminal_reason
        )
        await engine.read(failed)
        assert engine.errors() == [(1, ErrorCode.ENGINE_RESULT_ERROR.value)]


@asynchronous
async def test_an_aborted_result_of_a_turn_no_stop_was_sent_for_is_an_error(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.interrupted_result(uuid))
        assert engine.errors() == [(1, ErrorCode.ENGINE_RESULT_ERROR.value)]
        assert engine.claude.requests == []


@asynchronous
async def test_a_turn_whose_message_was_cancelled_ends_at_once(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        engine.claude.answer("interrupt", {"cancelled": ["another", uuid]})
        await engine.interrupt(1)
        assert engine.log() == ["1 done"]


@asynchronous
async def test_a_cancelled_message_leaves_the_turn_to_the_engines_own_in_its_window(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.text_delta("theirs"))
        engine.claude.answer("interrupt", {"cancelled": [uuid]})
        await engine.interrupt(1)
        assert engine.drive.runs_turn
        await engine.read(frames.interrupted_result("not it"))
        assert engine.log()[-2:] == ["1 figures 0 0 0.0", "1 done"]


@asynchronous
async def test_background_works_messages_do_not_keep_a_cancelled_turn_open(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        first = await engine.sent_turn(1)
        start = frames.task_started("k", run_id="r", tool_use_id="t")
        await engine.read(start, frames.result(first))
        uuid = await engine.sent_turn(2)
        await engine.read(
            frames.text_delta("the work's", parent_tool_use_id="t"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
            frames.task_updated("k", run_id="r", patch={}),
        )
        engine.claude.answer("interrupt", {"cancelled": [uuid]})
        await engine.interrupt(2)
        assert engine.log()[-1] == "2 done"


@asynchronous
async def test_an_answer_read_after_the_turns_result_changes_nothing(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("interrupt")
        uuid = await engine.sent_turn(1)
        engine.interrupt(1)
        await engine.until(lambda: engine.claude.requests == [STOP])
        await engine.read(frames.result(uuid))
        second = await engine.sent_turn(2)
        engine.claude.answer("interrupt", {"cancelled": [uuid]})
        await engine.until(lambda: engine.interrupts_answered == 1)
        assert engine.drive.open_turn == 2
        await engine.read(frames.result(second))
        assert engine.is_done(2)


@asynchronous
async def test_an_interrupt_of_no_running_turn_or_of_one_interrupted_changes_nothing(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.interrupt(1)
        await engine.sent_turn(2)
        await engine.interrupt(1)
        assert engine.claude.requests == []
        engine.claude.answer("interrupt", {"cancelled": []})
        await engine.interrupt(2)
        await engine.interrupt(2)
        assert engine.claude.requests == [STOP]
        assert engine.drive.runs_turn


@asynchronous
async def test_a_stop_behind_a_turns_frame_stops_it_though_a_message_is_still_read(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.connect = _wait_for_ever
        may_read = engine.work.may_read = asyncio.Event()
        engine.claude.play(frames.task_updated("k", run_id="r", patch={}))
        await engine.until(lambda: engine.work.read_in != [])
        engine.turn(1)
        engine.interrupt(1)
        await let_run(5)
        may_read.set()
        await engine.until(lambda: engine.is_done(1))
        assert engine.log() == ["1 done"]
        assert engine.claude.requests == []


@asynchronous
async def test_a_stop_whose_subprocess_is_released_first_is_over(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("interrupt")
        await engine.sent_turn(1)
        stop = engine.interrupt(1)
        await engine.until(lambda: engine.claude.requests == [STOP])
        await engine.release_subprocess()
        await engine.until(stop.done)
        assert engine.interrupts_answered == 0
        assert engine.log() == []


@asynchronous
async def test_a_stop_before_the_message_is_sent_ends_the_connect_and_the_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.connect = _wait_for_ever
        turn = engine.turn(1)
        await engine.until(lambda: engine.reaches != [])
        await engine.interrupt(1)
        await turn
        assert engine.log() == ["1 done"]
        assert engine.claude.requests == []
        assert engine.ledger.read().lines == ()


@asynchronous
async def test_a_stop_the_engine_never_answers_is_raised(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.never_answer("interrupt")
        await engine.sent_turn(1)
        with pytest.raises(Exception, match=r"^Control request timeout: interrupt$"):
            await engine.drive.interrupt(1)


# --- The turn's time ------------------------------------------------------------------------


@asynchronous
async def test_a_turn_past_its_time_is_stopped_with_its_error_first(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60.5).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        let_pass(60.5)
        await engine.until(lambda: engine.claude.requests == [STOP])
        await engine.read(frames.interrupted_result(uuid))
        assert engine.log()[0] == f"1 error {TIMED_OUT.format(60.5)}"
        assert engine.log()[-1] == "1 done"


@asynchronous
async def test_a_timed_out_turns_aborted_result_adds_no_error_to_its_timeout(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        uuid = await engine.sent_turn(1)
        let_pass(60)
        await engine.until(lambda: engine.interrupts_answered == 1)
        await engine.read(frames.interrupted_result("the engine's"), frames.interrupted_result(uuid))
        assert engine.errors() == [(1, ErrorCode.TURN_TIMEOUT.value)]
        assert engine.log()[-1] == "1 done"


@asynchronous
async def test_a_turn_past_its_time_before_its_message_is_sent_ends_at_once(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=0).running() as engine:
        engine.connect = _wait_for_ever
        await engine.turn(1)
        assert engine.log() == [f"1 error {TIMED_OUT.format(0)}", "1 done"]


@asynchronous
async def test_a_stopped_turn_is_not_timed_out_too(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        await engine.sent_turn(1)
        await engine.interrupt(1)
        let_pass(60)
        await engine.read()
        assert engine.log() == []
        assert engine.claude.requests == [STOP]


@asynchronous
async def test_a_wait_on_the_platform_stops_the_clock_of_its_own_turn_alone(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60).running() as engine:
        engine.drive.wait_on_platform("early", turn=1)
        engine.drive.platform_answered("early")
        engine.claude.answer("interrupt", {"cancelled": []})
        await engine.sent_turn(1)
        engine.drive.wait_on_platform("call", turn=1)
        let_pass(60)
        await engine.read()
        assert engine.claude.requests == []
        engine.drive.wait_on_platform("another turn's", turn=9)
        engine.drive.platform_answered("call")
        let_pass(60)
        await engine.until(lambda: engine.claude.requests == [STOP])


@asynchronous
async def test_a_subprocess_that_was_released_is_asked_nothing(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        engine.drive.release_subprocess()
        with pytest.raises(RuntimeError, match=r"^no Claude Code subprocess is connected$"):
            await engine.drive.interrupt(1)


@asynchronous
async def test_a_turn_whose_run_was_cancelled_before_it_began_is_ended_with_what_it_takes_in(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("held"))
        engine.drive.run_turn(turn_frame(2)).close()
        engine.drive.release_subprocess()
        await engine.drive.end_cut_turn()
        assert engine.log() == ["engine_turn None", "2 message.delta held", "2 done"]
        await engine.drive.end_cut_turn()
        assert engine.log()[-1] == "2 done"
        assert engine.drive.open_turn == 2


def test_a_platform_turns_end_names_no_origin(tmp_path: Path) -> None:
    async def run() -> None:
        async with TurnEngine(tmp_path).running() as engine:
            uuid = await engine.sent_turn(1)
            await engine.read(frames.result(uuid, origin={"kind": "task-notification"}))
            assert getattr(engine.delivery.sent[-1], "origin_kind", None) is ABSENT

    asyncio.run(run())
