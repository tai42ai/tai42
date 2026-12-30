"""A drive of thread ``t`` whose hold is taken away: while a tool of its step runs, or once it has indexed its pause;
and how a run whose drive was cut off ends."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_kit.interactions.park_index import LeaseLostError
from tai42_kit.time_testing import poll_until, wait_reached

from tai42_skeleton.interactions import continuation_dispatch
from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import drive
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ._asking_platform import AskingPlatform, ask_call, step
from ._rig import DURABLE, HeldTool, drive_key


def refresh_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh a held thread's lease every few milliseconds."""
    settings = SimpleNamespace(thread_lease_seconds=60, thread_lease_refresh_seconds=0.005)
    monkeypatch.setattr(thread_lease, "model_call_settings", lambda: settings)


async def other_call_back(platform: AskingPlatform) -> None:
    """Wait until a call of the step thread ``t`` runs is back, beside the one that still runs."""
    assert DURABLE in platform.stores.savers
    thread: Any = {"configurable": {"thread_id": stored_thread_name("alice", "t")}}

    async def back() -> bool:
        latest = platform.stores.savers[DURABLE].get_tuple(thread)
        return latest is not None and any(
            channel == "messages" and isinstance(value, list) and isinstance(value[-1], ToolMessage)
            for _task, channel, value in latest.pending_writes or []
        )

    await poll_until(back)


async def lost_while_a_tool_runs(platform: AskingPlatform, running: asyncio.Task[Any], held: HeldTool) -> None:
    """Take thread ``t``'s hold from the drive ``running`` while its ``slow`` tool runs, the step's other call back."""
    await wait_reached(held.running, "the drive's slow tool")
    await other_call_back(platform)
    await platform.stores.redis.delete(drive_key("t"))
    with pytest.raises(Exception, match="lost its hold on thread"):
        await running
    held.released.set()


async def worker_lost_while_a_tool_runs(platform: AskingPlatform, running: asyncio.Task[Any], held: HeldTool) -> None:
    """Let every lease of the resume ``running`` of thread ``t`` lapse while its ``slow`` tool runs, the step's other
    call back: what a lost worker leaves, no end recorded."""
    await wait_reached(held.running, "the drive's slow tool")
    await other_call_back(platform)
    thread = thread_key(DURABLE, stored_thread_name("alice", "t"))
    [resumed_step] = await pause_index().live_steps(thread)
    await platform.stores.redis.delete(pause_index().lease_key(thread, resumed_step), drive_key("t"))
    with pytest.raises(LeaseLostError):
        await running
    held.released.set()


def cut_off(outcome: Any) -> bool:
    """Whether ``outcome`` is the failed end of a run whose drive had begun and was cut off."""
    return (
        outcome["status"] == "error"
        and outcome["error_type"] == "DriveBegunError"
        and re.fullmatch(
            r"the run went on from its answer at \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ and was cut off before its end was "
            r"recorded; what it started may have run, so it is not started again and the run ends failed "
            r"\(thread '.+', step '.+'\)",
            outcome["error"],
        )
        is not None
    )


async def stopped_while_a_tool_runs(running: asyncio.Task[Any], held: HeldTool) -> None:
    """Stop the worker that drives ``running`` while its ``slow`` tool runs."""
    await wait_reached(held.running, "the drive's slow tool")
    for delivery in list(continuation_dispatch._CONTINUATION_TASKS):
        delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    held.released.set()


async def answered(platform: AskingPlatform, tool: str, *steps: Any) -> tuple[str, asyncio.Task[Any], HeldTool]:
    """A call on thread ``t`` paused on a question and answered, its resumed model answering ``steps``: the question,
    the resume running and the ``slow`` tool it holds at."""
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(ask_call("c1")))
    await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=list({"ask", "slow", tool}))
    question = (await platform.questions())[-1]
    platform.stores.script(*steps)
    return question, asyncio.create_task(platform.answer(question, "blue")), held


def lose_once_indexed(monkeypatch: pytest.MonkeyPatch, platform: AskingPlatform) -> None:
    """Take thread ``t``'s hold from the next drive that indexes a pause, before the pause is handed over."""
    persist_pause = drive.persist_pause

    async def _lost(*arguments: Any, **named: Any) -> None:
        monkeypatch.setattr(drive, "persist_pause", persist_pause)
        await persist_pause(*arguments, **named)
        await platform.stores.redis.delete(drive_key("t"))
        await asyncio.Event().wait()

    monkeypatch.setattr(drive, "persist_pause", _lost)


__all__ = [
    "answered",
    "cut_off",
    "lose_once_indexed",
    "lost_while_a_tool_runs",
    "other_call_back",
    "refresh_at_once",
    "stopped_while_a_tool_runs",
    "worker_lost_while_a_tool_runs",
]
