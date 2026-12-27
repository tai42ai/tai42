"""The engine's tasks: which are works, the events each makes, its result, and whose work an agent's act is."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import Message, TaskNotificationMessage, TaskStartedMessage, TaskUpdatedMessage
from claude_agent_sdk._internal.message_parser import parse_message

from tai42_agents.claude_code.engine.background_work import (
    Binding,
    BoundEvent,
    EngineTasks,
    finished_result,
)
from tai42_agents.claude_code.engine.protocol import EngineEvent
from tai42_agents.claude_code.engine.task_lineage import TaskLineage

from ._waits import DEADLINE_SECONDS, let_run

BOUND = 64
IN_FLIGHT = 9

type TaskMessage = TaskStartedMessage | TaskUpdatedMessage | TaskNotificationMessage


def _message(subtype: str, task_id: str, run_id: str | None, **members: Any) -> TaskMessage:
    raw = {"type": "system", "subtype": subtype, "task_id": task_id, "uuid": "u", "session_id": "s", **members}
    if run_id is not None:
        raw["run_id"] = run_id
    return cast("TaskMessage", parse_message(raw))


def started(task_id: str, run_id: str | None = None, *, background: bool = True, **members: Any) -> TaskMessage:
    run_id = run_id or f"{task_id}-run"
    return _message(
        "task_started", task_id, run_id, description=f"does {task_id}", is_backgrounded=background, **members
    )


def launched(
    lineage: TaskLineage, task_id: str, *, by: str | None, background: bool = True, run_id: str | None = None
) -> TaskMessage:
    """A start of an agent whose call ``by``'s agent made, read as the drive reads it: the call, then the start.

    A first run is called by ``<task>-call``, the id every message of its agent names; a resume by ``<run>-call``.
    """
    call_id = f"{task_id}-call" if run_id is None else f"{run_id}-call"
    call = {"type": "assistant", "message": {"role": "assistant", "model": "m", "content": [], "stop_reason": None}}
    call["message"]["content"] = [{"type": "tool_use", "id": call_id, "name": "Agent", "input": {}}]
    lineage.read_calls(
        cast("Message", parse_message(call | {"parent_tool_use_id": None if by is None else f"{by}-call"}))
    )
    start = started(task_id, run_id, background=background, tool_use_id=call_id)
    lineage.read_start(cast("TaskStartedMessage", start))
    return start


def start_message(task_id: str, run_id: str | None = None) -> TaskStartedMessage:
    return cast("TaskStartedMessage", started(task_id, run_id))


async def read_start(tasks: EngineTasks, lineage: TaskLineage, start: TaskMessage, turn: int) -> list[BoundEvent]:
    """Read a start as the drive reads one it tells at once: its run learned by the lineage, then by the tasks."""
    lineage.read_start(cast("TaskStartedMessage", start))
    return await tasks.read(start, turn)


def updated(task_id: str, run_id: str | None = None, **patch: Any) -> TaskMessage:
    return _message("task_updated", task_id, run_id or f"{task_id}-run", patch=patch)


def notified(task_id: str, run_id: str | None = None, **members: Any) -> TaskMessage:
    said = {"status": "completed", "summary": "the report", "output_file": "", **members}
    return _message("task_notification", task_id, run_id or f"{task_id}-run", **said)


def start_event(work_id: str, label: str, binding: Binding) -> BoundEvent:
    return BoundEvent(
        binding=binding, event=EngineEvent(name="background.started", data={"work_id": work_id, "label": label})
    )


def finish_event(work_id: str, turn: int, *, ok: bool, result: str, **path: str) -> BoundEvent:
    return BoundEvent(
        binding=Binding(turn=turn, work_id=work_id),
        event=EngineEvent(name="background.finished", data={"work_id": work_id, "ok": ok, "result": result, **path}),
    )


@pytest.fixture
def outbox(tmp_path: Path) -> Path:
    return tmp_path / ".outbox"


async def _turn_in_flight() -> int:
    return IN_FLIGHT


async def _read_received() -> None:
    """Nothing is unread."""


@pytest.fixture
def lineage() -> TaskLineage:
    return TaskLineage()


@pytest.fixture
def tasks(lineage: TaskLineage, outbox: Path) -> EngineTasks:
    return EngineTasks(
        lineage=lineage,
        turn_in_flight=_turn_in_flight,
        read_received=_read_received,
        event_result_max_bytes=BOUND,
        outbox_dir=outbox,
    )


# --- Which tasks are works ------------------------------------------------------------------


@pytest.mark.parametrize("task_type", ["local_agent", "local_bash"])
def test_a_foreground_task_makes_no_event(tasks: EngineTasks, task_type: str) -> None:
    async def go() -> None:
        assert await tasks.read(started("t", background=False, task_type=task_type), 1) == []
        assert tasks.open_works() == set()
        assert await tasks.read(notified("t"), 1) == []

    asyncio.run(go())


def test_an_awaited_resume_is_no_work(tasks: EngineTasks) -> None:
    async def go() -> None:
        assert await tasks.read(started("t", awaited=True), 1) == []
        assert tasks.open_works() == set()
        assert await tasks.read(notified("t"), 1) == []

    asyncio.run(go())


@pytest.mark.parametrize(
    ("task_type", "result"), [("local_agent", "the report"), ("local_bash", "the report\nthe output")]
)
def test_a_work_finishes_at_its_notification_and_not_at_its_terminal_update(
    tasks: EngineTasks, lineage: TaskLineage, tmp_path: Path, task_type: str, result: str
) -> None:
    output = tmp_path / "t.output"
    output.write_text("the output")

    async def go() -> None:
        start = started("t", task_type=task_type)
        assert await read_start(tasks, lineage, start, 1) == [start_event("t-run", "does t", Binding(turn=1))]
        assert await tasks.read(updated("t", status="completed", end_time=5), None) == []
        assert tasks.open_works() == {"t-run"}
        assert await tasks.work_of("t") == Binding(turn=1, work_id="t-run")
        assert await tasks.read(notified("t", output_file=str(output)), None) == [
            finish_event("t-run", 1, ok=True, result=result)
        ]
        assert tasks.open_works() == set()
        assert await tasks.read(notified("t"), None) == []

    asyncio.run(go())


@pytest.mark.parametrize("status", ["failed", "stopped"])
def test_a_notification_of_another_status_is_not_ok(tasks: EngineTasks, status: str) -> None:
    async def go() -> None:
        await tasks.read(started("t"), 1)
        assert await tasks.read(updated("t", status="killed"), 1) == []
        assert await tasks.read(notified("t", status=status), 1) == [
            finish_event("t-run", 1, ok=False, result="the report")
        ]

    asyncio.run(go())


@pytest.mark.parametrize("status", ["failed", "stopped"])
def test_an_agent_that_left_no_report_ends_with_its_summary_and_not_its_transcript(
    tasks: EngineTasks, tmp_path: Path, status: str
) -> None:
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type": "user"}')

    async def go() -> None:
        await tasks.read(started("t", task_type="local_agent"), 1)
        end = notified("t", status=status, summary="the agent ended early", output_file=str(transcript))
        assert await tasks.read(end, 1) == [finish_event("t-run", 1, ok=False, result="the agent ended early")]

    asyncio.run(go())


def test_an_update_that_ends_nothing_makes_no_event(tasks: EngineTasks) -> None:
    async def go() -> None:
        await tasks.read(started("t"), 1)
        assert await tasks.read(updated("t", status="running"), 1) == []
        assert await tasks.read(updated("t", is_backgrounded=True), 1) == []
        assert tasks.open_works() == {"t-run"}

    asyncio.run(go())


def test_a_task_moved_to_the_background_is_a_work_from_then(tasks: EngineTasks) -> None:
    async def go() -> None:
        assert await tasks.read(started("t", background=False), 1) == []
        assert await tasks.read(updated("t", is_backgrounded=True), 1) == [
            start_event("t-run", "does t", Binding(turn=1))
        ]
        assert tasks.open_works() == {"t-run"}
        assert await tasks.read(notified("t"), None) == [finish_event("t-run", 1, ok=True, result="the report")]

    asyncio.run(go())


@pytest.mark.parametrize("background", [True, False])
def test_an_awaited_run_is_no_work_when_moved_to_the_background(
    tasks: EngineTasks, lineage: TaskLineage, background: bool
) -> None:
    async def go() -> None:
        await read_start(tasks, lineage, started("t", background=background, awaited=True), 1)
        assert await tasks.read(updated("t", is_backgrounded=True), 1) == []
        assert tasks.open_works() == set()
        assert await tasks.work_of("t") == Binding(turn=IN_FLIGHT)
        assert await tasks.read(notified("t"), 1) == []

    asyncio.run(go())


def test_a_finished_task_does_not_move_to_the_background(tasks: EngineTasks) -> None:
    async def go() -> None:
        await tasks.read(started("t", background=False), 1)
        await tasks.read(notified("t"), 1)
        assert await tasks.read(updated("t", is_backgrounded=True), 1) == []
        assert tasks.open_works() == set()

    asyncio.run(go())


def test_a_resumed_run_is_another_work(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await read_start(tasks, lineage, started("t", "r1"), 1)
        await tasks.read(notified("t", "r1"), 1)
        assert await read_start(tasks, lineage, started("t", "r2"), 2) == [start_event("r2", "does t", Binding(turn=2))]
        assert await tasks.read(notified("t", "r1"), 2) == []
        assert tasks.open_works() == {"r2"}
        assert await tasks.work_of("t") == Binding(turn=2, work_id="r2")
        assert await tasks.read(notified("t", "r2"), 2) == [finish_event("r2", 2, ok=True, result="the report")]

    asyncio.run(go())


def test_a_work_started_by_a_work_after_the_turn_is_the_parents(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None), 1)
        assert await tasks.read(launched(lineage, "inner", by="outer"), None) == [
            start_event("inner-run", "does inner", Binding(turn=1, work_id="outer-run"))
        ]
        assert await tasks.read(notified("inner"), None) == [finish_event("inner-run", 1, ok=True, result="the report")]

    asyncio.run(go())


# --- What it raises on ----------------------------------------------------------------------


def test_a_start_in_no_turn_and_under_no_work_raises(tasks: EngineTasks) -> None:
    async def go() -> None:
        with pytest.raises(ValueError, match=r"^the engine started the task t in no turn and under no open work$"):
            await tasks.read(started("t"), None)

    asyncio.run(go())


@pytest.mark.parametrize("run_id", [None, "r"])
@pytest.mark.parametrize(
    ("subtype", "members"),
    [
        ("task_notification", {"status": "completed", "summary": "s", "output_file": ""}),
        ("task_updated", {"patch": {"is_backgrounded": True}}),
    ],
)
def test_a_report_on_a_run_never_started_raises(
    tasks: EngineTasks, subtype: str, members: dict[str, Any], run_id: str | None
) -> None:
    async def go() -> None:
        await tasks.read(started("t"), 1)
        with pytest.raises(
            ValueError, match=f"^the engine reported on a run it never started: task t, run_id {run_id}$"
        ):
            await tasks.read(_message(subtype, "t", run_id, **members), 1)

    asyncio.run(go())


@pytest.mark.parametrize("known", ["no", "in the foreground", "finished"])
def test_the_end_of_a_task_no_run_is_named_of_and_no_work_is_open_of_makes_no_event(
    tasks: EngineTasks, caplog: pytest.LogCaptureFixture, known: str
) -> None:
    async def go() -> None:
        if known != "no":
            await tasks.read(started("t", background=known == "finished"), 1)
        if known == "finished":
            await tasks.read(notified("t"), 1)
        await tasks.read(started("another"), 1)
        end = _message("task_notification", "t", None, status="stopped", summary="it was left", output_file="")
        assert await tasks.read(end, None) == []
        assert caplog.messages == ["a task an earlier Claude Code left running is over: it was left"]
        assert tasks.open_works() == {"another-run"}

    asyncio.run(go())


def test_an_output_file_that_cannot_be_read_raises(tasks: EngineTasks, tmp_path: Path) -> None:
    async def go() -> None:
        await tasks.read(started("t", task_type="local_bash"), 1)
        with pytest.raises(FileNotFoundError):
            await tasks.read(notified("t", output_file=str(tmp_path / "gone")), 1)

    asyncio.run(go())


# --- Whose an agent's act is ----------------------------------------------------------------


def test_the_act_of_a_background_agent_is_its_works(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await read_start(tasks, lineage, started("t"), 3)
        assert await tasks.work_of("t") == Binding(turn=3, work_id="t-run")

    asyncio.run(go())


def test_the_act_of_a_foreground_agent_under_a_background_one_is_the_outers(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None), 1)
        await tasks.read(launched(lineage, "inner", by="outer", background=False), None)
        assert await tasks.work_of("inner") == Binding(turn=1, work_id="outer-run")

    asyncio.run(go())


def test_the_act_of_a_foreground_agent_under_a_foreground_one_is_the_turn_in_flights(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None, background=False), 1)
        await tasks.read(launched(lineage, "inner", by="outer", background=False), 1)
        assert await tasks.work_of("inner") == Binding(turn=IN_FLIGHT)

    asyncio.run(go())


def test_an_unknown_parent_is_no_parent(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "t", by="never-seen", background=False), 1)
        assert await tasks.work_of("t") == Binding(turn=IN_FLIGHT)

    asyncio.run(go())


def test_a_finished_work_owns_no_act(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None), 1)
        await tasks.read(notified("outer"), 1)
        await tasks.read(launched(lineage, "inner", by="outer", background=False), 2)
        assert await tasks.work_of("inner") == Binding(turn=IN_FLIGHT)

    asyncio.run(go())


def test_two_agents_that_resumed_each_other_have_no_open_work_once_both_ended(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "a", by=None), 1)
        await tasks.read(launched(lineage, "b", by=None), 1)
        await tasks.read(notified("b"), 1)
        await tasks.read(launched(lineage, "b", by="a", run_id="b2"), 1)
        await tasks.read(notified("a"), 1)
        await tasks.read(launched(lineage, "a", by="b", run_id="a2"), 1)
        await tasks.read(notified("b", "b2"), 1)
        await tasks.read(notified("a", "a2"), 1)

    asyncio.run(go())
    found: list[Binding | None] = []
    walking = threading.Thread(
        target=lambda: found.extend(tasks.open_work_of(run) for run in ("a2", "b2")), daemon=True
    )
    walking.start()
    walking.join(DEADLINE_SECONDS)
    assert found == [None, None]


def test_the_open_work_of_a_task_is_the_nearest_from_it_up(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None), 3)
        await tasks.read(launched(lineage, "inner", by="outer", background=False), None)
        assert (
            tasks.open_work_of("outer-run") == tasks.open_work_of("inner-run") == Binding(turn=3, work_id="outer-run")
        )
        await tasks.read(notified("outer"), None)
        assert tasks.open_work_of("outer-run") is None
        assert tasks.open_work_of("inner-run") is None

    asyncio.run(go())


@pytest.mark.parametrize("task_id", [None, "never-seen"])
def test_no_run_and_an_unknown_one_have_no_open_work(tasks: EngineTasks, task_id: str | None) -> None:
    assert tasks.open_work_of(task_id) is None


async def _refuse(tasks: EngineTasks, lineage: TaskLineage, start: TaskStartedMessage) -> None:
    """Read a start and refuse it, as the turns' drive does."""
    lineage.read_start(start)
    await _refuse_read(tasks, lineage, start)


async def _refuse_read(tasks: EngineTasks, lineage: TaskLineage, start: TaskStartedMessage) -> None:
    lineage.refuse(start)
    await tasks.refuse(start)


async def _settled(act: Coroutine[Any, Any, Binding | None]) -> asyncio.Task[Binding | None]:
    """The act as far as it goes by itself."""
    waiting = asyncio.create_task(act)
    await let_run(5)
    return waiting


def test_an_agent_whose_start_is_refused_while_it_waits_has_no_turn_and_no_work(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        waiting = await _settled(tasks.work_of("t"))
        assert not waiting.done()
        await _refuse(tasks, lineage, start_message("t"))
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting is None
            assert await tasks.work_of("t") is None
        assert tasks.open_works() == set()

    asyncio.run(go())


def test_an_agent_resumed_after_its_refusal_is_its_new_runs(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await _refuse(tasks, lineage, start_message("t", "r1"))
        resumed = start_message("t", "r2")
        lineage.read_start(resumed)
        waiting = await _settled(tasks.work_of("t"))
        assert not waiting.done()
        await tasks.read(resumed, 2)
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting == Binding(turn=2, work_id="r2")

    asyncio.run(go())


def test_an_agent_resumed_in_two_held_turns_waits_for_the_second(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        first, second = start_message("t", "r1"), start_message("t", "r2")
        lineage.read_start(first)
        lineage.read_start(second)
        waiting = await _settled(tasks.work_of("t"))
        await _refuse_read(tasks, lineage, first)
        await let_run(5)
        assert not waiting.done()
        await tasks.read(second, 3)
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting == Binding(turn=3, work_id="r2")

    asyncio.run(go())


def test_an_agent_resumed_in_a_refused_turn_is_not_its_finished_runs(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await tasks.read(started("t", "r1"), 1)
        await tasks.read(notified("t", "r1"), 1)
        await _refuse(tasks, lineage, start_message("t", "r2"))
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await tasks.work_of("t") is None

    asyncio.run(go())


# --- The refused tasks that are to be stopped -----------------------------------------------


@pytest.mark.parametrize(
    ("background", "later", "works"),
    [
        (True, [], {"t"}),
        (False, [], set()),
        (False, [updated("t", is_backgrounded=True)], {"t"}),
        (False, [updated("t", status="completed")], set()),
        (True, [updated("t", status="completed"), notified("t")], set()),
    ],
    ids=["started there", "in the foreground", "moved there", "ended in the foreground", "ended"],
)
def test_a_refused_task_is_to_be_stopped_once_while_it_runs_in_the_background(
    tasks: EngineTasks, lineage: TaskLineage, background: bool, later: list[TaskMessage], works: set[str]
) -> None:
    async def go() -> None:
        await _refuse(tasks, lineage, cast("TaskStartedMessage", started("t", background=background)))
        for message in later:
            await tasks.refuse(message)
        assert tasks.take_refused_works() == works
        assert tasks.take_refused_works() == set()

    asyncio.run(go())


def test_a_refused_task_resumed_in_a_turn_still_held_is_stopped_only_where_that_one_is_refused_too(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        first, second = start_message("t", "r1"), start_message("t", "r2")
        lineage.read_start(first)
        lineage.read_start(second)
        await _refuse_read(tasks, lineage, first)
        assert tasks.take_refused_works() == set()
        await _refuse_read(tasks, lineage, second)
        assert tasks.take_refused_works() == {"t"}

    asyncio.run(go())


def test_an_open_works_agent_resumed_in_a_refused_turn_has_no_open_work(
    tasks: EngineTasks, lineage: TaskLineage
) -> None:
    async def go() -> None:
        await tasks.read(launched(lineage, "outer", by=None), 1)
        await tasks.read(launched(lineage, "inner", by="outer", background=False), 1)
        await tasks.read(notified("inner"), 1)
        assert tasks.open_work_of("inner-run") == Binding(turn=1, work_id="outer-run")
        await _refuse(tasks, lineage, start_message("inner", "r2"))
        assert tasks.open_work_of("r2") is None
        assert tasks.open_work_of("outer-run") == Binding(turn=1, work_id="outer-run")

    asyncio.run(go())


# --- An act that waits ----------------------------------------------------------------------


def test_a_resumed_agents_act_waits_for_the_start_that_resumed_it(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        await read_start(tasks, lineage, started("t", "r1"), 1)
        await tasks.read(notified("t", "r1"), 1)
        waiting = await _settled(tasks.work_of("t"))
        assert not waiting.done()
        await read_start(tasks, lineage, started("t", "r2"), 2)
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting == Binding(turn=2, work_id="r2")

    asyncio.run(go())


def test_an_agents_act_is_judged_once_what_was_received_before_it_is_read(lineage: TaskLineage, outbox: Path) -> None:
    async def go() -> None:
        is_read = asyncio.Event()

        async def read_received() -> None:
            await is_read.wait()

        tasks = EngineTasks(
            lineage=lineage,
            turn_in_flight=_turn_in_flight,
            read_received=read_received,
            event_result_max_bytes=BOUND,
            outbox_dir=outbox,
        )
        await _refuse(tasks, lineage, start_message("t", "r1"))
        waiting = await _settled(tasks.work_of("t"))
        assert not waiting.done()
        resumed = start_message("t", "r2")
        lineage.read_start(resumed)
        await tasks.read(resumed, 2)
        is_read.set()
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting == Binding(turn=2, work_id="r2")

    asyncio.run(go())


def test_whose_work_waits_for_the_agents_start(tasks: EngineTasks, lineage: TaskLineage) -> None:
    async def go() -> None:
        waiting = asyncio.create_task(tasks.work_of("t"))
        await read_start(tasks, lineage, started("other"), 1)
        await asyncio.sleep(0)
        assert not waiting.done()
        await read_start(tasks, lineage, started("t"), 1)
        async with asyncio.timeout(DEADLINE_SECONDS):
            assert await waiting == Binding(turn=1, work_id="t-run")

    asyncio.run(go())


def test_an_act_waits_for_its_turn_while_the_messages_are_read(lineage: TaskLineage, outbox: Path) -> None:
    async def go() -> None:
        opened = asyncio.Event()

        async def turn_in_flight() -> int:
            await opened.wait()
            return IN_FLIGHT

        tasks = EngineTasks(
            lineage=lineage,
            turn_in_flight=turn_in_flight,
            read_received=_read_received,
            event_result_max_bytes=BOUND,
            outbox_dir=outbox,
        )
        await read_start(tasks, lineage, started("t", background=False), 1)
        waiting = asyncio.create_task(tasks.work_of("t"))
        await asyncio.sleep(0)
        async with asyncio.timeout(DEADLINE_SECONDS):
            await tasks.read(started("other"), 1)
            assert not waiting.done()
            opened.set()
            assert await waiting == Binding(turn=IN_FLIGHT)

    asyncio.run(go())


def test_a_turn_that_cannot_be_told_raises(lineage: TaskLineage, outbox: Path) -> None:
    async def turn_in_flight() -> int:
        raise LookupError("no turn")

    async def go() -> None:
        tasks = EngineTasks(
            lineage=lineage,
            turn_in_flight=turn_in_flight,
            read_received=_read_received,
            event_result_max_bytes=BOUND,
            outbox_dir=outbox,
        )
        await read_start(tasks, lineage, started("t", background=False), 1)
        with pytest.raises(LookupError, match=r"^no turn$"):
            await tasks.work_of("t")

    asyncio.run(go())


def test_an_agents_act_raises_what_ended_the_wait_for_what_was_received(outbox: Path) -> None:
    async def read_received() -> None:
        raise ConnectionError("no reading")

    async def go() -> None:
        tasks = EngineTasks(
            lineage=TaskLineage(),
            turn_in_flight=_turn_in_flight,
            read_received=read_received,
            event_result_max_bytes=BOUND,
            outbox_dir=outbox,
        )
        await tasks.read(started("t"), 1)
        with pytest.raises(ConnectionError, match=r"^no reading$"):
            await tasks.work_of("t")

    asyncio.run(go())


# --- The result -----------------------------------------------------------------------------


def _notification(output_file: Path | str, summary: str = "done") -> dict[str, Any]:
    return {"summary": summary, "output_file": str(output_file)}


def test_a_report_is_the_result_and_the_transcript_is_not_read(outbox: Path) -> None:
    data = _notification("/no/such/transcript")
    assert finished_result(data, BOUND, outbox, 1, "w", is_command=False) == ("done", None)


def test_no_output_file_gives_the_summary(outbox: Path) -> None:
    assert finished_result(_notification(""), BOUND, outbox, 1, "w", is_command=True) == ("done", None)


def test_the_output_follows_the_summary(outbox: Path, tmp_path: Path) -> None:
    output = tmp_path / "t.output"
    output.write_bytes(b"caf\xc3\xa9 \xff\n")
    assert finished_result(_notification(output), BOUND, outbox, 1, "w", is_command=True) == (
        "done\ncaf\u00e9 \\xff\n",
        None,
    )
    assert not outbox.exists()


@pytest.mark.parametrize("size", [BOUND - len("done\n") + 1, BOUND, BOUND + 1, 10 * BOUND])
def test_an_output_past_the_bound_is_kept_whole_beside_its_head(outbox: Path, tmp_path: Path, size: int) -> None:
    output = tmp_path / "t.output"
    output.write_bytes(b"x" * size)
    result, path = finished_result(_notification(output), BOUND, outbox, 7, "w", is_command=True)
    assert result == "done\n" + "x" * (BOUND - len("done\n"))
    assert path == ".outbox/7/w"
    assert (tmp_path / path).read_bytes() == b"x" * size


def test_a_result_of_the_bound_is_whole(outbox: Path) -> None:
    assert finished_result(_notification("", "x" * BOUND), BOUND, outbox, 1, "w", is_command=True) == (
        "x" * BOUND,
        None,
    )


@pytest.mark.parametrize("character", ["\u00e9", "\u20ac", "\ud83d"])
def test_a_report_past_the_bound_is_kept_whole_and_cut_between_characters(
    outbox: Path, tmp_path: Path, character: str
) -> None:
    report = "x" * (BOUND - 1) + character
    result, path = finished_result(_notification("", report), BOUND, outbox, 7, "w", is_command=False)
    assert result == "x" * (BOUND - 1)
    assert path == ".outbox/7/w"
    assert (tmp_path / path).read_bytes().decode(errors="surrogatepass") == report


def test_the_event_of_a_cut_result_names_the_whole(tasks: EngineTasks, tmp_path: Path) -> None:
    async def go() -> None:
        await tasks.read(started("t"), 2)
        assert await tasks.read(notified("t", summary="x" * 100), None) == [
            finish_event("t-run", 2, ok=True, result="x" * BOUND, result_path=".outbox/2/t-run")
        ]
        assert (tmp_path / ".outbox/2/t-run").read_text() == "x" * 100

    asyncio.run(go())
