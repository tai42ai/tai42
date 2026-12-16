"""The turns Claude Code begins by itself: their number, their refusal, and a platform turn that crosses them."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine.engine_turns import origin_kind
from tai42_agents.claude_code.engine.error_codes import ErrorCode
from tai42_agents.claude_code.engine.protocol import TurnOpenedFrame

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_turn_engine import TurnEngine

PEER = {"kind": "peer"}
STOP = {"subtype": "interrupt", "cancel_queued": True}


def _lines(engine: TurnEngine) -> list[str]:
    return [str(line) for line in engine.ledger.read().lines]


# --- What begins a turn ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "kind"),
    [
        ({"kind": "peer"}, "peer"),
        ({"kind": "human", "subkind": None}, "human"),
        ({"kind": "task-notification", "subkind": "scheduled-trigger"}, "task-notification/scheduled-trigger"),
        ({"kind": "no list holds it"}, "no list holds it"),
        (None, None),
    ],
)
def test_the_kind_is_the_origins_own_word(origin: dict[str, Any] | None, kind: str | None) -> None:
    assert origin_kind(origin) == kind


@pytest.mark.parametrize(
    ("first", "asked"),
    [
        (frames.echo("e", "go", origin={"kind": "task-notification", "subkind": "x"}), "task-notification/x"),
        (frames.echo("e", "go"), "unattributed"),
        (frames.stream_event({"type": "message_start", "message": {}}), "None"),
        (frames.assistant(frames.text("a")), "None"),
        (frames.task_started("k", run_id="r", tool_use_id="t"), "None"),
        (frames.result(origin=PEER), "None"),
    ],
)
@asynchronous
async def test_a_turns_first_message_asks_its_number(tmp_path: Path, first: frames.Frame, asked: str) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(first)
        assert engine.log() == [f"engine_turn {asked}"]
        assert engine.drive.holds_engine_turn
        assert not engine.drive.runs_turn
        assert engine.drive.open_turn is None


@asynchronous
async def test_what_the_engine_says_of_itself_begins_no_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.init(),
            frames.state_changed("running"),
            frames.command_lifecycle("u", "queued"),
            frames.bridge_state("ready", detail=""),
            frames.conversation_reset("new"),
        )
        assert engine.log() == []


@asynchronous
async def test_the_drives_own_message_shown_late_begins_no_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.result(uuid))
        sent = engine.log()
        await engine.read(frames.echo(uuid, "hello"))
        assert engine.log() == sent


@asynchronous
async def test_an_echo_without_a_uuid_has_no_line(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.echo("e", "go", origin=PEER) | {"uuid": None})
        assert engine.log() == ["engine_turn peer"]
        assert _lines(engine) == []


# --- A turn that gets its number ------------------------------------------------------------


@asynchronous
async def test_what_was_held_is_written_under_the_number_and_the_rest_follows(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.echo("e", "go", origin=PEER), frames.text_delta("a"))
        assert _lines(engine) == ["unopened e"]
        waiting = asyncio.create_task(engine.drive.turn_in_flight())
        engine.open_engine_turn(3)
        assert await waiting == 3
        assert _lines(engine) == ["3 e"]
        await engine.read(frames.text_delta("b"), frames.result("whatever", origin={"kind": "human"}))
        assert engine.log() == [
            "engine_turn peer",
            "3 message.delta a",
            "3 message.delta b",
            "3 message.final done",
            "3 figures 5 2 0.00012",
            "3 done human",
        ]


@asynchronous
async def test_a_result_without_an_origin_ends_the_turn_with_none(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.result(text=""))
        await engine.open_engine_turn(1)
        assert engine.log()[-1] == "1 done None"
        assert engine.drive.open_turn == 1


@asynchronous
async def test_the_turns_held_are_asked_one_at_a_time_in_order(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.echo("a", "go"),
            frames.result(text="first", total_cost_usd=1),
            frames.echo("b", "go", origin=PEER),
            frames.result(text="second", total_cost_usd=3),
        )
        assert engine.log() == ["engine_turn unattributed"]
        await engine.open_engine_turn(1)
        assert _lines(engine) == ["1 a", "unopened b"]
        assert engine.log()[-1] == "engine_turn peer"
        await engine.open_engine_turn(2)
        assert _lines(engine) == ["1 a", "2 b"]
        assert engine.log() == [
            "engine_turn unattributed",
            "1 message.final first",
            "1 figures 5 2 1.0",
            "1 done None",
            "engine_turn peer",
            "2 message.final second",
            "2 figures 5 2 2.0",
            "2 done None",
        ]


@asynchronous
async def test_a_held_results_cost_is_counted_where_it_was_read(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.result(text="", total_cost_usd=2), frames.conversation_reset("new"), frames.text_delta("x")
        )
        await engine.open_engine_turn(1)
        assert engine.log()[1] == "1 figures 5 2 2.0"


@asynchronous
async def test_an_unechoed_turn_drops_the_lines_that_stood_when_it_began(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.ledger.record_unopened("earlier")
        await engine.read(frames.text_delta("a"), frames.result(), frames.echo("later", "go"))
        assert _lines(engine) == ["unopened earlier", "unopened later"]
        await engine.open_engine_turn(1)
        assert _lines(engine) == ["unopened later"]


@asynchronous
async def test_an_answer_to_no_held_turn_changes_nothing(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.drive.run_engine_turn(TurnOpenedFrame(seq=1, turn=4))
        await engine.read(frames.text_delta("a"))
        await engine.drive.run_engine_turn(TurnOpenedFrame(seq=99, turn=4))
        await engine.drive.run_engine_turn(TurnOpenedFrame(seq=99, error=engine.refusal))
        assert engine.claude.requests == []
        assert engine.drive.holds_engine_turn
        assert not engine.drive.runs_turn


@asynchronous
async def test_a_task_no_tool_use_started_is_its_turns(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.sent_turn(1)
        await engine.read(frames.task_started("k", run_id="r", tool_use_id="t") | {"tool_use_id": None})
        assert engine.log() == ["1 background.started r"]


@asynchronous
async def test_a_task_started_between_turns_is_its_turns_once_numbered(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.result(text=""),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
        )
        assert engine.log() == ["engine_turn None"]
        await engine.open_engine_turn(5)
        assert engine.log()[1:] == [
            "5 background.started r",
            "5 figures 5 2 0.00012",
            "5 done None",
            "5/r tool.call c",
            "5/r tool.call u",
            "5/r background.started s",
            "5/r background.finished r",
        ]
        assert not engine.drive.holds_engine_turn


@asynchronous
async def test_an_open_works_messages_wait_for_no_number(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        await engine.read(frames.task_started("k", run_id="r", tool_use_id="t"), frames.result(uuid, text=""))
        before = len(engine.log())
        await engine.read(
            frames.echo("e", "go", origin=PEER),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
        )
        assert engine.log()[before:] == ["engine_turn peer", "1/r tool.call c", "1/r background.finished r"]


# --- The stop and the time of an engine's turn ----------------------------------------------


@asynchronous
async def test_a_stopped_engines_turn_ends_at_the_next_result(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        await engine.read(frames.text_delta("a"))
        engine.open_engine_turn(1)
        await engine.drive.turn_in_flight()
        await engine.interrupt(1)
        assert engine.claude.requests == [STOP]
        assert engine.drive.runs_turn
        await engine.read(frames.interrupted_result())
        assert engine.errors() == []
        assert engine.log()[-1] == "1 done None"


@asynchronous
async def test_an_engines_turn_that_opens_after_a_stopped_one_writes_its_aborted_results_error(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        uuid = await engine.sent_turn(1)
        engine.claude.answer("interrupt", {"cancelled": [uuid]})
        await engine.interrupt(1)
        assert engine.log() == ["1 done"]
        await engine.read(frames.text_delta("cut"))
        engine.open_engine_turn(2)
        await engine.drive.turn_in_flight()
        await engine.read(frames.interrupted_result())
        assert engine.errors() == [(2, ErrorCode.ENGINE_RESULT_ERROR.value)]
        assert engine.log()[-1] == "2 done None"


@asynchronous
async def test_an_engines_turn_has_the_same_time(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path, turn_timeout_seconds=60).running() as engine:
        engine.claude.answer("interrupt", {"cancelled": []})
        await engine.read(frames.text_delta("a"))
        turn = engine.open_engine_turn(1)
        await engine.drive.turn_in_flight()
        let_pass(60)
        await turn
        assert engine.claude.requests == [STOP]
        assert engine.log()[-1] == (
            "1 error the turn ran longer than TAI_AGENTS_CLAUDE_TURN_TIMEOUT_SECONDS (60); it was stopped"
        )
        await engine.read(frames.interrupted_result())
        assert engine.errors() == [(1, ErrorCode.TURN_TIMEOUT.value)]


@asynchronous
async def test_an_engines_turn_that_is_cut_ends_with_no_origin(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"))
        turn = engine.open_engine_turn(1)
        await engine.drive.turn_in_flight()
        await engine.drive.end_cut_turn()
        await turn
        assert engine.log()[-1] == "1 done None"


# --- A refused open -------------------------------------------------------------------------


@asynchronous
async def test_a_refused_turn_is_interrupted_and_dropped_to_its_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {})
        await engine.read(frames.echo("e", "go", origin=PEER), frames.text_delta("a"))
        await engine.refuse_engine_turn()
        assert engine.claude.requests == [{"subtype": "interrupt"}]
        assert engine.interrupts_answered == 1
        assert "the session refused a turn the engine began: " in caplog.text
        assert "turn 1 ran since the event" in caplog.text
        await engine.read(
            frames.text_delta("b"), frames.interrupted_result() | {"total_cost_usd": 1}, frames.text_delta("next")
        )
        assert engine.log() == ["engine_turn peer", "engine_turn None"]
        assert _lines(engine) == ["unopened e"]
        await engine.read(frames.result(text="", total_cost_usd=3))
        await engine.open_engine_turn(2)
        assert engine.log()[-2:] == ["2 figures 5 2 2.0", "2 done None"]
        assert _lines(engine) == []


@asynchronous
async def test_a_refused_turn_that_had_ended_is_not_interrupted_and_the_next_is_asked(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"), frames.result(), frames.echo("b", "go", origin=PEER))
        await engine.refuse_engine_turn()
        assert engine.claude.requests == []
        assert engine.log() == ["engine_turn None", "engine_turn peer"]
        await engine.drive.run_engine_turn(TurnOpenedFrame(seq=1, turn=4))
        assert not engine.drive.runs_turn


@asynchronous
async def test_a_refused_turns_tasks_are_dropped_with_it_until_resumed(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.result(),
            frames.echo("b", "go", origin=PEER),
            frames.task_updated("k", run_id="r", patch={}),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
        )
        await engine.refuse_engine_turn()
        await engine.read(
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
            frames.agent_call("w", by="t"),
            frames.task_started("m", run_id="v", tool_use_id="w", parent_task_id="k"),
            frames.task_notification("m", run_id="v", tool_use_id="w"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
        )
        engine.open_engine_turn(2)
        await engine.drive.turn_in_flight()
        await engine.read(
            frames.task_notification("n", run_id="s", tool_use_id="u"),
            frames.task_started("k", run_id="r2", tool_use_id="t2"),
        )
        assert engine.work.read_in == [("task_started", "k", 2)]
        assert engine.work.refused == ["k", "n", "m"]
        assert engine.log() == ["engine_turn None", "engine_turn peer", "2 background.started r2"]


@asynchronous
async def test_an_agent_of_a_refused_turn_resumed_in_the_foreground_writes_on_the_next_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.task_started("k", run_id="r", tool_use_id="t"), frames.result())
        await engine.refuse_engine_turn()
        assert engine.lineage.is_refused("k")
        await engine.sent_turn(2)
        await engine.read(
            frames.task_started("k", run_id="r2", tool_use_id="t", is_backgrounded=False),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
        )
        assert engine.log() == ["engine_turn None", "2 tool.call c"]


async def _hold_a_turn_that_resumes_the_first_ones_agent(engine: TurnEngine, *late: frames.Frame) -> None:
    """Have two turns held: the second reads ``late``, then resumes the first one's agent, which uses a tool."""
    await engine.read(
        frames.task_started("k", run_id="r", tool_use_id="t", is_backgrounded=False),
        frames.result(),
        frames.echo("b", "go", origin=PEER),
        *late,
        frames.task_started("k", run_id="r2", tool_use_id="t2", is_backgrounded=False),
        frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="t"),
    )


def _tool_calls(engine: TurnEngine) -> list[str]:
    return [line for line in engine.log() if "tool.call" in line]


@asynchronous
async def test_an_agent_resumed_before_its_first_turn_is_refused_writes_on_the_turn_that_resumed_it(
    tmp_path: Path,
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await _hold_a_turn_that_resumes_the_first_ones_agent(engine)
        await engine.refuse_engine_turn()
        engine.open_engine_turn(2)
        await engine.drive.turn_in_flight()
        await engine.read(frames.assistant(frames.tool_use("d", "Bash", {}), parent_tool_use_id="t"))
        assert _tool_calls(engine) == ["2 tool.call c", "2 tool.call d"]


@asynchronous
async def test_an_agent_resumed_in_a_held_turn_writes_on_the_platform_turn_that_takes_it(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await _hold_a_turn_that_resumes_the_first_ones_agent(engine)
        await engine.refuse_engine_turn()
        await engine.sent_turn(2)
        assert _tool_calls(engine) == ["2 tool.call c"]


@asynchronous
async def test_what_a_refused_turns_agent_wrote_before_it_was_resumed_is_dropped(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        late = frames.assistant(frames.tool_use("late", "Bash", {}), parent_tool_use_id="t")
        await _hold_a_turn_that_resumes_the_first_ones_agent(engine, late)
        await engine.refuse_engine_turn()
        engine.open_engine_turn(2)
        await engine.drive.turn_in_flight()
        assert _tool_calls(engine) == ["2 tool.call c"]


@asynchronous
async def test_a_restart_ends_the_interrupt_of_a_refused_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("interrupt")
        await engine.read(frames.text_delta("a"))
        refusing = engine.refuse_engine_turn()
        await engine.until(lambda: engine.claude.requests == [{"subtype": "interrupt"}])
        await engine.release_subprocess()
        await engine.until(refusing.done)
        assert engine.interrupts_answered == 0


@asynchronous
async def test_a_refused_turn_a_restart_ended_takes_nothing_of_the_next_turns(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.hold("interrupt")
        await engine.read(frames.text_delta("refused"))
        refusing = engine.refuse_engine_turn()
        await engine.until(lambda: engine.claude.requests == [{"subtype": "interrupt"}])
        client = engine.drive._connected()
        await engine.release_subprocess()
        await engine.until(refusing.done)
        engine.drive.use_subprocess(client, ())
        engine.start(engine.drive.read_messages())
        uuid = await engine.sent_turn(1)
        await engine.read(frames.text_delta("a word"), frames.result(uuid))
        assert engine.log()[1:] == ["1 message.delta a word", "1 message.final done", "1 figures 5 2 0.00012", "1 done"]


@asynchronous
async def test_a_task_of_a_refused_turn_held_beside_the_next_is_refused_as_that_one_opens(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.result(),
            frames.echo("b", "go", origin=PEER),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
        )
        await engine.refuse_engine_turn()
        assert engine.work.refused == ["k"]
        engine.open_engine_turn(2)
        await engine.drive.turn_in_flight()
        assert engine.work.refused == ["k", "n"]


async def _refuse_a_turn_held_behind_a_works(engine: TurnEngine, *beside: frames.Frame) -> None:
    """Have turn 1 of Claude Code's own start the work ``r`` of the agent ``k``, and refuse the one ``beside`` is in."""
    await engine.read(
        frames.agent_call("t"),
        frames.task_started("k", run_id="r", tool_use_id="t"),
        frames.result(),
        frames.echo("b", "go", origin=PEER),
        *beside,
        frames.text_delta("refused"),
        frames.result(),
    )
    engine.open_engine_turn(1)
    await engine.until(lambda: len(engine.asked()) == 2)
    engine.refuse_engine_turn()
    engine.delivery.sent.clear()


@asynchronous
async def test_what_an_earlier_turns_work_did_beside_a_refused_turn_is_told(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await _refuse_a_turn_held_behind_a_works(
            engine,
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
            frames.task_notification("n", run_id="s", tool_use_id="u"),
            frames.task_notification("k", run_id="r", tool_use_id="t"),
        )
        await engine.until(lambda: not engine.drive.holds_engine_turn)
        assert engine.log() == [
            "1/r tool.call u",
            "1/r background.started s",
            "1/s background.finished s",
            "1/r background.finished r",
        ]
        assert engine.work.refused == []


@asynchronous
async def test_an_open_works_agent_a_refused_turn_resumed_is_dropped_with_that_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await _refuse_a_turn_held_behind_a_works(
            engine,
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
            frames.task_notification("n", run_id="s", tool_use_id="u"),
            frames.agent_call("v"),
            frames.task_started("n", run_id="s2", tool_use_id="v"),
            frames.assistant(frames.tool_use("c", "Bash", {}), parent_tool_use_id="u"),
            frames.task_notification("n", run_id="s2", tool_use_id="v"),
        )
        await engine.until(lambda: not engine.drive.holds_engine_turn)
        assert engine.log() == ["1/r tool.call u", "1/r background.started s", "1/s background.finished s"]
        assert engine.work.refused == ["n"]
        assert [run for run in engine.work.read_in if run[1] == "n"] == [
            ("task_started", "n", None),
            ("task_notification", "n", None),
        ]


@asynchronous
async def test_a_refused_turn_is_held_until_the_end_of_a_work_beside_it_is_told(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        end = frames.task_notification("k", run_id="r", tool_use_id="t")
        started = len(engine.work.read_in) + 1
        await _refuse_a_turn_held_behind_a_works(engine, end)
        engine.work.may_read = asyncio.Event()
        await engine.until(lambda: len(engine.work.read_in) > started)
        assert engine.drive.holds_engine_turn
        assert engine.work.open_work_of("k") is not None
        engine.work.may_read.set()
        await engine.until(lambda: not engine.drive.holds_engine_turn)
        assert engine.log() == ["1/r background.finished r"]


@asynchronous
async def test_a_task_a_refused_turn_starts_after_its_refusal_is_refused(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {})
        await engine.read(frames.text_delta("a"))
        await engine.refuse_engine_turn()
        await engine.read(frames.text_delta("b"), frames.task_started("k", run_id="r", tool_use_id="t"))
        assert engine.work.refused == ["k"]


@asynchronous
async def test_what_the_refusal_of_a_held_start_raises_is_raised(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.work.refusal_failure = OSError("held")
        await engine.read(frames.task_started("k", run_id="r", tool_use_id="t"), frames.result())
        with pytest.raises(OSError, match=r"^held$"):
            await engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[-1].seq, error=engine.refusal))


@asynchronous
async def test_what_the_refusal_of_a_start_taken_out_of_a_held_turn_raises_is_raised(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.result(),
            frames.echo("b", "go", origin=PEER),
            frames.agent_call("u", by="t"),
            frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id="k"),
        )
        await engine.refuse_engine_turn()
        engine.work.refusal_failure = OSError("taken out")
        with pytest.raises(OSError, match=r"^taken out$"):
            await engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[-1].seq, turn=2))


@pytest.mark.parametrize("has_ended", [False, True])
@asynchronous
async def test_what_the_refusal_of_a_start_just_read_raises_ends_the_reading(tmp_path: Path, has_ended: bool) -> None:
    engine = TurnEngine(tmp_path)
    engine.claude.answer("interrupt", {})
    parent = "k" if has_ended else None

    async def run() -> None:
        async with engine.running():
            await engine.read(frames.task_started("k", run_id="r", tool_use_id="t"))
            if has_ended:
                await engine.read(frames.result())
            await engine.refuse_engine_turn()
            engine.work.refusal_failure = OSError("just read")
            await engine.read(
                frames.agent_call("u", by="t" if has_ended else None),
                frames.task_started("n", run_id="s", tool_use_id="u", parent_task_id=parent),
            )

    with pytest.raises(OSError, match=r"^just read$"):
        await run()


@asynchronous
async def test_an_engines_turn_is_open_from_its_number_before_any_of_it_runs(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"))
        run = engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[-1].seq, turn=5))
        assert engine.drive.open_turn == 5
        assert engine.drive.runs_turn
        run.close()


@asynchronous
async def test_an_engines_turn_whose_run_was_cancelled_before_it_began_is_ended_and_no_other_asked_for(
    tmp_path: Path,
) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"), frames.result(), frames.echo("b", "go", origin=PEER))
        engine.drive.run_engine_turn(TurnOpenedFrame(seq=engine.asked()[-1].seq, turn=4)).close()
        engine.drive.release_subprocess()
        await engine.drive.end_cut_turn()
        assert engine.log() == [
            "engine_turn None",
            "4 message.delta a",
            "4 message.final done",
            "4 figures 5 2 0.00012",
            "4 done None",
        ]


@asynchronous
async def test_a_platform_turn_answers_the_engine_turn_it_takes(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.text_delta("a"))
        await engine.sent_turn(6)
        assert engine.delivery.acknowledge(TurnOpenedFrame(seq=engine.asked()[0].seq, error=engine.refusal)) is None


@asynchronous
async def test_a_platform_turn_takes_nothing_of_a_refused_one(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {})
        await engine.read(frames.text_delta("a"))
        await engine.refuse_engine_turn()
        waiting = asyncio.create_task(engine.drive.turn_in_flight())
        uuid = await engine.sent_turn(2)
        await engine.read(frames.text_delta("b"), frames.task_started("k", run_id="r", tool_use_id="t"))
        assert not waiting.done()
        await engine.read(frames.interrupted_result(), frames.text_delta("mine"), frames.result(uuid))
        assert await waiting == 2
        assert engine.log() == [
            "engine_turn None",
            "2 message.delta mine",
            "2 message.final done",
            "2 figures 5 2 0.00012",
            "2 done",
        ]


@asynchronous
async def test_a_refused_turn_that_took_the_platforms_message_in_ends_that_turn(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.claude.answer("interrupt", {})
        await engine.read(frames.text_delta("a"))
        await engine.refuse_engine_turn()
        uuid = await engine.sent_turn(2)
        await engine.read(frames.result(uuid))
        assert engine.log()[-1] == "2 done"


# --- A platform turn that crosses them ------------------------------------------------------


@asynchronous
async def test_a_platform_turn_takes_every_held_turn_and_the_one_in_flight(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.drive.report_error(ErrorCode.REMOTE_CONTROL_REFUSED, "no terminal")
        engine.ledger.record_unopened("old")
        await engine.read(
            frames.echo("a", "go", origin=PEER),
            frames.result(text="first", total_cost_usd=1),
            frames.echo("b", "go"),
            frames.text_delta("half"),
        )
        seq = engine.asked()[0].seq
        uuid = await engine.sent_turn(6)
        assert _lines(engine) == ["6 a"]
        await engine.drive.run_engine_turn(TurnOpenedFrame(seq=seq, turn=9))
        await engine.read(
            frames.result(text="second", total_cost_usd=2), frames.result(uuid, text="mine", total_cost_usd=4)
        )
        assert engine.log() == [
            "engine_turn peer",
            "6 error no terminal",
            "6 message.final first",
            "6 figures 5 2 1.0",
            "6 message.delta half",
            "6 message.final second",
            "6 figures 5 2 1.0",
            "6 message.final mine",
            "6 figures 5 2 2.0",
            "6 done",
        ]


@asynchronous
async def test_a_platform_turn_that_takes_an_unechoed_turn_has_its_own_messages_line(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        engine.ledger.record_unopened("old")
        await engine.read(frames.text_delta("a"), frames.result(), frames.echo("b", "go"))
        uuid = await engine.sent_turn(6)
        assert _lines(engine) == [f"6 {uuid}"]


@pytest.mark.parametrize(
    ("held", "lines"),
    [
        ([], ["unopened old"]),
        ([frames.echo("a", "go"), frames.result()], ["6 a"]),
        ([frames.text_delta("a"), frames.result()], []),
    ],
)
@asynchronous
async def test_the_take_stands_where_the_message_is_never_sent(
    tmp_path: Path, held: list[frames.Frame], lines: list[str]
) -> None:
    async def refuse() -> bool:
        return False

    async with TurnEngine(tmp_path).running() as engine:
        engine.ledger.record_unopened("old")
        await engine.read(*held)
        engine.connect = refuse
        await engine.turn(6)
        assert _lines(engine) == lines
        assert engine.log()[-1] == "6 done"


@asynchronous
async def test_a_cancelled_message_ends_the_turn_with_the_engines_one_it_took(tmp_path: Path) -> None:
    async with TurnEngine(tmp_path).running() as engine:
        await engine.read(frames.echo("a", "go"), frames.text_delta("half"))
        uuid = await engine.sent_turn(6)
        engine.claude.answer("interrupt", {"cancelled": [uuid]})
        await engine.interrupt(6)
        assert engine.drive.runs_turn
        await engine.read(frames.interrupted_result())
        assert engine.errors() == []
        assert engine.log()[-1] == "6 done"
