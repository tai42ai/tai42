"""The engine whole, in what its Claude Code has of the platform: its tools, its person's answers, its open works."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tai42_agents.claude_code.engine import background_work
from tai42_agents.claude_code.engine.protocol import (
    ABSENT,
    Absent,
    AnswerFrame,
    AskFrame,
    AskRaisedFrame,
    CallFrame,
    CallResultFrame,
    DescribeFrame,
    DescribeResultFrame,
    EngineTurnFrame,
    EventFrame,
    InterruptFrame,
    ReachTool,
    ShutdownFrame,
    ShutdownResultFrame,
    TurnDoneFrame,
    TurnFrame,
    TurnOpenedFrame,
)

from . import _claude_sdk_frames as frames
from ._asynchronous import asynchronous, let_pass
from ._claude_sdk_fake import Connected
from ._claude_turn_engine import turn_frame
from ._engine_home import DEADLINE_SECONDS, start_frame
from ._engine_life import CANCELLED, Holder, Life, a_first_turn, a_life, credentials
from ._session_home import enter_session_home

STATUS = ReachTool(name="status", description="Read a status")
EVENTS = ReachTool(name="events", description="List the events")


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A socket's path is bounded by the kernel: it is named from the home, as the engine names it.
    enter_session_home(tmp_path, monkeypatch)


def turn(number: int, *reach: ReachTool) -> TurnFrame:
    return replace(turn_frame(number), reach=list(reach))


def described(name: str) -> DescribeResultFrame:
    return DescribeResultFrame(name=name, definition={"name": name, "description": f"The {name}", "schema": {}})


def call_result(call: CallFrame, result: str) -> CallResultFrame:
    return CallResultFrame(call_id=call.call_id, ok=True, result=result)


def tool_text(answer: dict[str, Any]) -> tuple[str, bool]:
    (content,) = answer["content"]
    return content["text"], answer["isError"]


def sent[F](holder: Holder, kind: type[F]) -> list[F]:
    return [frame for frame in holder.read if isinstance(frame, kind)]


def work_events(holder: Holder) -> list[tuple[int, str | Absent, str, dict[str, Any]]]:
    return [
        (frame.turn, frame.work_id, frame.event.name, frame.event.data)
        for frame in sent(holder, EventFrame)
        if frame.event.name.startswith("background.")
    ]


def errors(holder: Holder) -> list[str]:
    return [frame.event.data["code"] for frame in sent(holder, EventFrame) if frame.event.name == "error"]


async def until(is_so: Callable[[], object]) -> None:
    async with asyncio.timeout(DEADLINE_SECONDS):
        while not is_so():
            await asyncio.sleep(0.001)


async def end_of[T](task: asyncio.Task[T]) -> T:
    async with asyncio.timeout(DEADLINE_SECONDS):
        return await task


async def listed(life: Life) -> list[str]:
    async with asyncio.timeout(DEADLINE_SECONDS):
        return [tool["name"] for tool in await life.claude.list_tools("tai42")]


async def a_turn_with_a_tool(life: Life, holder: Holder) -> str:
    """Run turn 1 to where Claude Code has listed its one tool, and return its message's uuid."""
    holder.send(turn(1, STATUS))
    uuid = await life.next_message()
    listing = asyncio.create_task(listed(life))
    await holder.next(DescribeFrame)
    holder.send(described("status"))
    assert await end_of(listing) == ["status"]
    return uuid


# --- The platform's tools -------------------------------------------------------------------


@asynchronous
async def test_claude_code_starts_with_the_platforms_server_its_hook_and_its_permissions() -> None:
    async with a_life() as (life, holder):
        holder.send(credentials("c-2", settings={"permissions": {"allow": ["Read"]}}), turn(1))
        await life.next_message()
        options = (await life.claude.next(Connected)).options
        assert isinstance(options.mcp_servers, dict)
        assert list(options.mcp_servers) == ["tai42"]
        assert options.hooks is not None
        assert [(event, [hook.matcher for hook in hooks]) for event, hooks in options.hooks.items()] == [
            ("PreToolUse", ["mcp__tai42__.*"])
        ]
        assert json.loads(str(options.settings)) == {
            "permissions": {"allow": ["Read", "mcp__tai42__*"], "blockWritesOutsideWorkingDirectories": True}
        }


@asynchronous
async def test_a_tool_is_described_once_for_each_claude_code_started_in_a_turn() -> None:
    async with a_life() as (life, holder):
        holder.send(turn(1, STATUS, EVENTS))
        uuid = await life.next_message()
        listing = asyncio.create_task(listed(life))
        await holder.next(DescribeFrame, 2)
        holder.send(described("events"), described("status"))
        assert await end_of(listing) == ["status", "events"]
        assert await listed(life) == ["status", "events"]
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame)

        # Other credentials between turns start another, on the reach and the definitions there are.
        holder.send(credentials("c-2", model="two"))
        await until(lambda: life.disconnects() == 1 and len(life.clients) == 2)
        holder.send(turn(2, EVENTS, STATUS))
        uuid = await life.next_message()
        assert await listed(life) == ["status", "events"]
        assert [frame.name for frame in sent(holder, DescribeFrame)] == ["status", "events"]
        life.claude.play(frames.result(uuid))
        await holder.next(TurnDoneFrame, 2)

        holder.send(turn(3, STATUS))
        await life.next_message()
        assert len(life.clients) == 3
        listing = asyncio.create_task(listed(life))
        assert (await holder.next(DescribeFrame, 3)).name == "status"
        holder.send(described("status"))
        assert await end_of(listing) == ["status"]


@asynchronous
async def test_a_turns_call_gets_the_platforms_result_and_its_clock_stands_meanwhile() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        await a_turn_with_a_tool(life, holder)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {"id": "a"}, tool_use_id="u"))
        call = await holder.next(CallFrame)
        assert (call.turn, call.work_id, call.name, call.arguments) == (1, ABSENT, "status", {"id": "a"})
        let_pass(2 * start_frame().turn_timeout_seconds)
        holder.send(credentials("c-2", model="one"))
        await holder.taken("c-2")
        assert errors(holder) == []
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)
        let_pass(start_frame().turn_timeout_seconds)
        await until(lambda: errors(holder) == ["turn_timeout"])


@asynchronous
async def test_a_call_of_a_stopped_turn_is_not_sent_under_the_next() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        holder.send(turn(1))
        uuid = await life.next_message()
        assert await listed(life) == []
        # Its agent's start is not read yet, so the call waits.
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        # A request answered after the call's hook was asked for: the hook has run.
        assert await listed(life) == []
        holder.send(InterruptFrame(id="stop", turn=1))
        await life.requested()
        life.claude.play(frames.interrupted_result(uuid))
        await holder.next(TurnDoneFrame)

        holder.send(turn(2))
        await life.next_message()
        life.claude.play(frames.task_started("k", run_id="r", tool_use_id="t", is_backgrounded=False))
        assert tool_text(await end_of(calling)) == ("call u was stopped with its turn", True)
        assert sent(holder, CallFrame) == []


# --- The person's answers -------------------------------------------------------------------


@asynchronous
async def test_a_turns_permission_question_gets_the_persons_decision() -> None:
    async with a_life() as (life, holder):
        holder.send(turn(1))
        await life.next_message()
        asking = asyncio.create_task(life.claude.ask_permission("Bash", {"command": "ls"}, tool_use_id="u"))
        asked = await holder.next(AskFrame)
        assert (asked.turn, asked.work_id) == (1, ABSENT)
        assert asked.question.startswith("Bash\n")
        holder.send(
            AskRaisedFrame(seq=asked.seq, ask_id="ask-1"),
            AnswerFrame(id="a-1", ask_id="ask-1", outcome="answered", answer={"decision": "deny"}),
        )
        answer = await end_of(asking)
        assert (answer["behavior"], answer["message"]) == ("deny", "the person denied Bash")


# --- Background work ------------------------------------------------------------------------


@asynchronous
async def test_a_work_acts_after_its_turn_and_holds_back_a_restart_until_its_end() -> None:
    async with a_life() as (life, holder):
        uuid = await a_turn_with_a_tool(life, holder)
        life.claude.play(
            frames.task_started("k", run_id="r", tool_use_id="t", description="look"),
            frames.task_started("f", run_id="s", tool_use_id="v", is_backgrounded=False),
            frames.result(uuid),
        )
        await holder.next(TurnDoneFrame)
        holder.send(credentials("c-2", model="two"))
        await holder.taken("c-2")

        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        call = await holder.next(CallFrame)
        assert (call.turn, call.work_id) == (1, "r")
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)
        asking = asyncio.create_task(
            life.claude.ask_permission("Bash", {"command": "ls"}, tool_use_id="w", agent_id="k")
        )
        asked = await holder.next(AskFrame)
        assert (asked.turn, asked.work_id) == (1, "r")
        holder.send(AskRaisedFrame(seq=asked.seq, error="no one is there"))
        assert (await end_of(asking))["message"] == "no one is there"
        assert life.disconnects() == 0

        life.claude.play(
            frames.task_updated("k", run_id="r", patch={"status": "completed"}),
            frames.task_notification("k", run_id="r", tool_use_id="t", summary="found it"),
        )
        await until(lambda: len(life.clients) == 2)
        assert work_events(holder) == [
            (1, ABSENT, "background.started", {"work_id": "r", "label": "look"}),
            (1, "r", "background.finished", {"work_id": "r", "ok": True, "result": "found it"}),
        ]


@asynchronous
async def test_a_works_call_stops_no_turns_clock() -> None:
    async with a_life() as (life, holder):
        life.claude.answer("interrupt", CANCELLED)
        await a_turn_with_a_tool(life, holder)
        life.claude.play(frames.task_started("k", run_id="r", tool_use_id="t"))
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        call = await holder.next(CallFrame)
        assert call.work_id == "r"
        let_pass(start_frame().turn_timeout_seconds)
        await until(lambda: errors(holder) == ["turn_timeout"])
        # The stop of the turn does not end the work's call.
        await life.requested()
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)


@asynchronous
async def test_a_works_result_past_the_bound_is_whole_in_the_workspaces_outbox() -> None:
    async with a_life() as (life, holder):
        holder.send(turn(1))
        await life.next_message()
        life.claude.play(
            frames.task_started("k", run_id="r", tool_use_id="t"),
            frames.task_notification("k", run_id="r", tool_use_id="t", summary="x" * 65537),
        )
        await until(lambda: len(work_events(holder)) == 2)
        _, _, _, finished = work_events(holder)[1]
        assert finished["result"] == "x" * 65536
        assert finished["result_path"] == ".outbox/1/r"
        assert Path(".outbox/1/r").read_text() == "x" * 65537


@asynchronous
async def test_the_agent_of_a_refused_turn_reaches_neither_a_tool_nor_the_person() -> None:
    async with a_life() as (life, holder):
        await a_first_turn(life, holder)
        life.claude.answer("interrupt", CANCELLED)
        life.claude.play(frames.text_delta("a"), frames.task_started("k", run_id="r", tool_use_id="t"))
        asked = await holder.next(EngineTurnFrame)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w", agent_id="k"))
        holder.send(TurnOpenedFrame(seq=asked.seq, error="turn 1 ran since the event"))
        assert tool_text(await end_of(calling)) == ("bridge outside a turn names no open work", True)
        assert (await end_of(asking))["message"] == "ask outside a turn names no open work"
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []
        assert work_events(holder) == []


@asynchronous
async def test_the_agent_of_a_refused_turn_resumed_in_another_acts_for_its_new_work() -> None:
    async with a_life() as (life, holder):
        life.claude.play(frames.result(await a_turn_with_a_tool(life, holder)))
        await holder.next(TurnDoneFrame)
        life.claude.answer("interrupt", CANCELLED)
        life.claude.play(frames.text_delta("a"), frames.task_started("k", run_id="r", tool_use_id="t"))
        asked = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=asked.seq, error="turn 1 ran since the event"))
        await life.requested()
        life.claude.play(frames.interrupted_result())

        holder.send(turn(2, STATUS))
        await life.next_message()
        life.claude.play(frames.task_started("k", run_id="s", tool_use_id="t", description="look"))
        await until(lambda: work_events(holder))
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        call = await holder.next(CallFrame)
        assert (call.turn, call.work_id) == (2, "s")
        holder.send(call_result(call, "up"))
        assert tool_text(await end_of(calling)) == ('"up"', False)
        assert work_events(holder) == [(2, ABSENT, "background.started", {"work_id": "s", "label": "look"})]


class HeldAgentActs:
    """A tool call and a permission question of an agent resumed in a turn that waits for its number."""

    def __init__(self, life: Life, resuming: EngineTurnFrame) -> None:
        self.resuming = resuming
        self.calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        self.asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w", agent_id="k"))

    async def are_cut(self) -> None:
        """Wait until Claude Code's end has ended both."""
        for act in (self.calling, self.asking):
            with pytest.raises(ConnectionError):
                await end_of(act)


async def a_refused_agent_resumed_in_a_held_turn(life: Life, holder: Holder) -> HeldAgentActs:
    """Have an agent of a refused turn started again by the next, and act while that turn is held."""
    life.claude.play(frames.result(await a_turn_with_a_tool(life, holder)))
    await holder.next(TurnDoneFrame)
    life.claude.play(frames.task_started("k", run_id="r1", tool_use_id="t"), frames.result())
    refused = await holder.next(EngineTurnFrame)
    holder.send(TurnOpenedFrame(seq=refused.seq, error="turn 1 ran since the event"))
    life.claude.play(frames.task_started("k", run_id="r2", tool_use_id="t2", description="look"), frames.result())
    acts = HeldAgentActs(life, await holder.next(EngineTurnFrame, 2))
    # The call comes after its hook's answer: a request answered after each shows both are with the engine.
    for _ in range(2):
        assert await listed(life) == ["status"]
    assert not acts.calling.done()
    assert not acts.asking.done()
    assert sent(holder, CallFrame) == []
    assert sent(holder, AskFrame) == []
    return acts


@pytest.mark.parametrize("is_taken_by_a_platform_turn", [False, True])
@asynchronous
async def test_an_agent_resumed_in_a_held_turn_acts_for_its_new_work_once_the_turn_has_its_number(
    is_taken_by_a_platform_turn: bool,
) -> None:
    async with a_life() as (life, holder):
        acts = await a_refused_agent_resumed_in_a_held_turn(life, holder)
        holder.send(turn(2, STATUS) if is_taken_by_a_platform_turn else TurnOpenedFrame(seq=acts.resuming.seq, turn=2))
        call, asked = await holder.next(CallFrame), await holder.next(AskFrame)
        assert (call.turn, call.work_id) == (asked.turn, asked.work_id) == (2, "r2")
        holder.send(call_result(call, "up"), AskRaisedFrame(seq=asked.seq, error="no one is there"))
        assert tool_text(await end_of(acts.calling)) == ('"up"', False)
        assert (await end_of(acts.asking))["message"] == "no one is there"


@asynchronous
async def test_an_agent_resumed_in_a_held_turn_is_refused_with_it() -> None:
    async with a_life() as (life, holder):
        acts = await a_refused_agent_resumed_in_a_held_turn(life, holder)
        holder.send(TurnOpenedFrame(seq=acts.resuming.seq, error="turn 1 ran since the event"))
        assert tool_text(await end_of(acts.calling)) == ("bridge outside a turn names no open work", True)
        assert (await end_of(acts.asking))["message"] == "ask outside a turn names no open work"
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []


@asynchronous
async def test_a_held_agents_acts_end_with_the_claude_code_they_came_from() -> None:
    async with a_life() as (life, holder):
        acts = await a_refused_agent_resumed_in_a_held_turn(life, holder)
        holder.send(credentials("c-2", model="two"))
        await acts.are_cut()
        await until(lambda: len(life.clients) == 2)
        holder.send(TurnOpenedFrame(seq=acts.resuming.seq, turn=2))
        await until(lambda: work_events(holder))
        await life.acted()
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []


# --- An act behind messages that are not read yet -------------------------------------------


class SlowRead:
    """The read of a finished work's result, which lasts until the test ends it."""

    def __init__(self) -> None:
        self._may_end = threading.Event()
        self._failure: Exception | None = None

    def result(self, *_: object) -> tuple[str, None]:
        assert self._may_end.wait(DEADLINE_SECONDS)
        if self._failure is not None:
            raise self._failure
        return "done", None

    def end(self, failure: Exception | None = None) -> None:
        self._failure = failure
        self._may_end.set()


@contextmanager
def a_slow_read(life: Life, monkeypatch: pytest.MonkeyPatch) -> Iterator[SlowRead]:
    """Have Claude Code write the end of a work, behind which every later message stays unread."""
    slow = SlowRead()
    monkeypatch.setattr(background_work, "finished_result", slow.result)
    life.claude.play(
        frames.task_started("b", run_id="rb", tool_use_id="tb"),
        frames.task_notification("b", run_id="rb", tool_use_id="tb"),
    )
    try:
        yield slow
    finally:
        slow.end()


async def received(life: Life) -> None:
    """Wait until the engine has every message played, and every act asked for, whether or not they are read."""
    # A call comes after its hook's answer, so a request answered after each shows it is there.
    for _ in range(2):
        assert await listed(life) == ["status"]


async def nothing_is_left(life: Life, holder: Holder) -> None:
    """Wait until the life is over, and with it every task but the test's."""
    async with asyncio.timeout(DEADLINE_SECONDS):
        await asyncio.wait({life.running, holder.reading})
        while asyncio.all_tasks() != {asyncio.current_task()}:
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("is_received_before", [False, True])
@asynchronous
async def test_a_refused_agents_acts_wait_for_the_unread_start_that_resumes_it(
    monkeypatch: pytest.MonkeyPatch, is_received_before: bool
) -> None:
    async with a_life() as (life, holder):
        life.claude.play(frames.result(await a_turn_with_a_tool(life, holder)))
        await holder.next(TurnDoneFrame)
        life.claude.play(frames.task_started("k", run_id="r1", tool_use_id="t"), frames.result())
        refused = await holder.next(EngineTurnFrame)
        holder.send(TurnOpenedFrame(seq=refused.seq, error="turn 1 ran since the event"), turn(2, STATUS))
        await life.next_message()
        with a_slow_read(life, monkeypatch) as slow:
            life.claude.play(frames.task_started("k", run_id="r2", tool_use_id="t2"))
            if is_received_before:
                await received(life)
            asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w", agent_id="k"))
            calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
            await received(life)
            assert not asking.done()
            assert not calling.done()
            slow.end()
            asked, call = await holder.next(AskFrame), await holder.next(CallFrame)
            assert (asked.turn, asked.work_id) == (call.turn, call.work_id) == (2, "r2")


@pytest.mark.parametrize("agent_id", [None, "k"])
@asynchronous
async def test_the_acts_of_a_turn_whose_beginning_is_unread_are_not_the_ended_turns(
    monkeypatch: pytest.MonkeyPatch, agent_id: str | None
) -> None:
    async with a_life() as (life, holder):
        uuid = await a_turn_with_a_tool(life, holder)
        life.claude.play(frames.task_started("k", run_id="r1", tool_use_id="t", is_backgrounded=False))
        with a_slow_read(life, monkeypatch) as slow:
            life.claude.play(
                frames.task_notification("k", run_id="r1", tool_use_id="t"),
                frames.result(uuid),
                frames.text_delta("a"),
                frames.task_started("k", run_id="r2", tool_use_id="t2", is_backgrounded=False),
            )
            calling = asyncio.create_task(
                life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id=agent_id)
            )
            asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w", agent_id=agent_id))
            await received(life)
            assert sent(holder, CallFrame) == []
            assert sent(holder, AskFrame) == []
            slow.end()
            begun = await holder.next(EngineTurnFrame)
            holder.send(TurnOpenedFrame(seq=begun.seq, turn=2))
            call, asked = await holder.next(CallFrame), await holder.next(AskFrame)
            assert (call.turn, call.work_id) == (asked.turn, asked.work_id) == (2, ABSENT)
            assert not calling.done()
            assert not asking.done()


@asynchronous
async def test_a_tool_not_described_in_a_turn_whose_beginning_is_unread_is_that_turns_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with a_life() as (life, holder):
        holder.send(turn(1, STATUS))
        uuid = await life.next_message()
        with a_slow_read(life, monkeypatch) as slow:
            life.claude.play(frames.result(uuid), frames.text_delta("a"))
            listing = asyncio.create_task(listed(life))
            await until(lambda: life.engine._bridge._listing.locked())
            slow.end()
            begun = await holder.next(EngineTurnFrame)
            holder.send(TurnOpenedFrame(seq=begun.seq, turn=2))
            await holder.next(DescribeFrame)
            holder.send(DescribeResultFrame(name="status", error="no such tool"))
            assert await end_of(listing) == []
            assert [(frame.turn, frame.event.name) for frame in sent(holder, EventFrame)][-1] == (2, "error")


@asynchronous
async def test_an_act_behind_a_read_that_fails_ends_with_the_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    async with a_life() as (life, holder):
        await a_turn_with_a_tool(life, holder)
        with a_slow_read(life, monkeypatch) as slow:
            asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w"))
            calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
            await received(life)
            slow.end(OSError("the output is gone"))
            for act in (asking, calling):
                with pytest.raises(ConnectionError):
                    await end_of(act)
            await nothing_is_left(life, holder)
        with pytest.raises(OSError, match=r"^the output is gone$"):
            await life.running
        assert sent(holder, AskFrame) == []
        assert sent(holder, CallFrame) == []


@pytest.mark.parametrize("exit_code", [0, 1])
@asynchronous
async def test_an_act_behind_a_read_ends_with_the_claude_code_that_exits(
    monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    async with a_life() as (life, holder):
        await a_turn_with_a_tool(life, holder)
        with a_slow_read(life, monkeypatch) as slow:
            acts = [
                asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w")),
                asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u")),
            ]
            await received(life)
            life.claude.die(exit_code)
            for act in acts:
                with pytest.raises(ConnectionError):
                    await end_of(act)
            slow.end()
            await nothing_is_left(life, holder)


# --- The shutdown ---------------------------------------------------------------------------


@asynchronous
async def test_a_shutdown_ends_the_acts_of_a_held_turns_agent() -> None:
    async with a_life() as (life, holder):
        acts = await a_refused_agent_resumed_in_a_held_turn(life, holder)
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await acts.are_cut()
        assert sent(holder, CallFrame) == []
        assert sent(holder, AskFrame) == []
        await life.running


@asynchronous
async def test_a_shutdown_ends_a_turn_in_its_call_and_is_answered_once_the_call_is() -> None:
    async with a_life() as (life, holder):
        await a_turn_with_a_tool(life, holder)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
        call = await holder.next(CallFrame)
        holder.send(ShutdownFrame(id="end"))
        await holder.next(TurnDoneFrame)
        with pytest.raises(ConnectionError):
            await end_of(calling)
        assert sent(holder, ShutdownResultFrame) == []
        holder.send(call_result(call, "up"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        await life.running


@asynchronous
async def test_a_call_that_waits_is_not_sent_where_the_shutdown_cuts_the_interrupt_of_its_turn() -> None:
    async with a_life() as (life, holder):
        life.claude.hold("interrupt")
        await a_turn_with_a_tool(life, holder)
        calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u", agent_id="k"))
        # A request answered after the call's hook was asked for: the hook has run.
        assert await listed(life) == ["status"]
        holder.send(InterruptFrame(id="stop", turn=1))
        await life.requested()
        holder.send(ShutdownFrame(id="end"))
        assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
        with pytest.raises(ConnectionError):
            await end_of(calling)
        assert [frame.turn for frame in sent(holder, TurnDoneFrame)] == [1]
        assert sent(holder, CallFrame) == []
        await life.running


@asynchronous
async def test_a_shutdown_ends_the_acts_behind_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async with a_life() as (life, holder):
        await a_turn_with_a_tool(life, holder)
        with a_slow_read(life, monkeypatch):
            asking = asyncio.create_task(life.claude.ask_permission("Bash", {}, tool_use_id="w"))
            calling = asyncio.create_task(life.claude.call_tool("tai42", "status", {}, tool_use_id="u"))
            await received(life)
            holder.send(ShutdownFrame(id="end"))
            assert await holder.to_the_end() == ShutdownResultFrame(id="end", ok=True)
            for act in (asking, calling):
                with pytest.raises(ConnectionError):
                    await end_of(act)
            await nothing_is_left(life, holder)
            assert sent(holder, AskFrame) == []
            assert sent(holder, CallFrame) == []
