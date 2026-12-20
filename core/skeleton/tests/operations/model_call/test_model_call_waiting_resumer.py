"""A resume a resumer waits for is redelivered by nobody: a lost hold on its thread is the run's failed end, recorded on
its step and raised to that resumer; a thread busy past the bound is the ``409``, the step left to the next call on the
thread."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import RunFailed, RunTerminalFailed
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.errors import ThreadBusyError
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.operations.model_call.pause.thread_wait import UNHELD_STEP_CAUSE

from ._asking_platform import AskingPlatform, answer, ask_call, asking_platform, step, tool_call
from ._lost_drive import refresh_at_once
from ._rig import DURABLE, HeldTool, drive_key

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_ON_T = stored_thread_name("alice", "t")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    refresh_at_once(monkeypatch)
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _paused_on_a_caller_ask(platform: AskingPlatform, *tools: str) -> str:
    platform.stores.script(step(ask_call("c1", to="caller")))
    await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", *tools])
    [question] = await platform.questions()
    return question


async def _ended_failed(
    platform: AskingPlatform, question: str, raised: RunTerminalFailed, error: dict[str, str]
) -> None:
    """The run ended failed with ``error``: raised, recorded, nothing of it left, and nothing redelivered."""
    failed = {"status": "error", **error}
    assert raised.outcome == failed
    for _pass in range(2):
        [end] = await platform.ends("t")
        assert (end.resolution, end.value) == ("terminal", RunFailed(outcome=failed))
        assert await platform.live_steps("t") == []
        assert await platform.standing() == []
        assert not await platform.store.continuation_due_present(platform.redis, question)
        await reaper.redeliver_due_continuations_once()


async def test_a_waited_for_resume_that_loses_its_thread_ends_the_run_failed(platform: AskingPlatform) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    question = await _paused_on_a_caller_ask(platform, "slow")
    platform.stores.script(step(ask_call("c2"), tool_call("slow", "c3")))
    visiting = asyncio.create_task(platform.resume(question, "blue"))
    await wait_reached(held.running, "the resumed run's slow tool")
    await platform.stores.redis.delete(drive_key("t"))
    with pytest.raises(RunTerminalFailed) as raised:
        await visiting
    held.released.set()

    lost = (
        f"the model call lost its hold on thread {_ON_T} while running (its lease expired or another worker took it); "
        "what it wrote stands in the thread"
    )
    await _ended_failed(platform, question, raised.value, {"error_type": "ThreadDriveLostError", "error": lost})


async def test_a_waited_for_resume_whose_thread_stays_busy_is_refused_and_its_step_ended_by_the_next_call(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = await _paused_on_a_caller_ask(platform)
    [live] = await platform.live_steps("t")
    bounds = iter([0])
    monkeypatch.setattr(
        thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=next(bounds, 5))
    )
    await platform.stores.redis.set(drive_key("t"), "another worker", px=300)
    platform.stores.script()
    with pytest.raises(ThreadBusyError) as raised:
        await platform.resume(question, "blue")

    busy = f"thread {_ON_T} is still busy after 0 seconds: a call is still running on it"
    assert (raised.value.status, str(raised.value)) == (409, busy)
    for _pass in range(2):
        assert await platform.ends("t") == []
        assert await platform.live_steps("t") == [live]
        assert await platform.standing() == []
        assert not await platform.store.continuation_due_present(platform.redis, question)
        await reaper.redeliver_due_continuations_once()

    await platform.stores.redis.delete(drive_key("t"))
    platform.stores.script(answer("went on"))
    assert await platform.run(input={"text": "next"}, thread="t", checkpoint_provider=DURABLE) == "went on"

    [end] = await platform.ends("t")
    assert (end.resolution, end.value) == (
        "aborted",
        RunFailed(outcome={"status": "aborted", "reason": UNHELD_STEP_CAUSE}),
    )
    assert await platform.live_steps("t") == []
    assert platform.tool_lines("t")[0] == '{"answer": "blue", "reply_to": null, "params": null}'
