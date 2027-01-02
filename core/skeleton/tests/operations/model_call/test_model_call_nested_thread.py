"""A model call made from inside another, where both name one thread or each other's: refused at once on the thread of a
call it runs inside, waiting its turn as a run of its own, ended by the bound where two calls wait for each other."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.retry import RetryLevel
from tai42_contract.states import StateContext
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until, wait_reached

from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.tool_runs import supervisor
from tai42_skeleton.operations.tool_runs.in_flight import _SUPERVISORS

from ..._fakes.scripted_chat import answer
from ..._fakes.tool_runs_redis import FakeRedis as ToolRunsRedis
from ..._fakes.tool_runs_wiring import wire_tool_runs
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool, drive_key

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_REFUSED = "thread t is the thread of the call this one runs inside: give it another thread, or none"


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _on_the_same_thread(platform: AskingPlatform) -> None:
    """A saved model call ``inner`` on thread ``t``."""
    await platform.saved_call("inner", thread="t", checkpoint_provider=DURABLE)


def _outer(platform: AskingPlatform, *tools: str) -> Any:
    return platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=list(tools))


async def test_a_call_on_its_own_callers_thread_is_refused_at_once(platform: AskingPlatform) -> None:
    await _on_the_same_thread(platform)
    platform.stores.script(step(tool_call("inner", input={"text": "nested"})), answer("went on"))
    nested = platform.stores.script()

    assert await _outer(platform, "inner") == "went on"
    assert nested.sent == []
    [refusal] = platform.tool_lines("t")
    assert _REFUSED in refusal


async def test_a_call_on_the_thread_of_the_call_two_levels_up_is_refused_at_once(platform: AskingPlatform) -> None:
    await _on_the_same_thread(platform)
    await platform.saved_call("middle", thread="m", checkpoint_provider=DURABLE, tools=["inner"])
    platform.stores.script(step(tool_call("middle", input={"text": "between"})), answer("went on"))
    platform.stores.script(step(tool_call("inner", input={"text": "nested"})), answer("the middle's answer"))
    nested = platform.stores.script()

    assert await _outer(platform, "middle") == "went on"
    assert nested.sent == []
    [refusal] = platform.tool_lines("m")
    assert _REFUSED in refusal
    assert platform.tool_lines("t") == ["the middle's answer"]


async def test_a_resumed_runs_call_on_its_own_thread_is_refused_at_once(platform: AskingPlatform) -> None:
    await _on_the_same_thread(platform)
    platform.stores.script(step(ask_call("c1")))
    paused = await _outer(platform, "ask", "inner")
    assert isinstance(paused, SuspendedInteraction)
    platform.stores.script(step(tool_call("inner", "c2", input={"text": "nested"})), answer("went on"))
    nested = platform.stores.script()

    await platform.answer(paused.interaction_id, "blue")

    assert nested.sent == []
    assert _REFUSED in platform.tool_lines("t")[-1]
    assert platform.stores.lines()[-1] == ("ai", "went on")


async def test_a_job_a_call_started_and_does_not_wait_for_waits_for_its_turn_on_the_thread(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _on_the_same_thread(platform)
    monkeypatch.setenv("TAI_TOOL_RUNS_REDIS_URL", "redis://localhost:6379/0")
    wire_tool_runs(monkeypatch, client_ctx=client_ctx_yielding(ToolRunsRedis()))
    held, started = HeldTool(), []

    @platform.app.tools.tool(force=True, name="submit")
    async def submit() -> str:
        """Start the saved call as a background run."""
        door = StateContext(door="api:tools", candidates=None, thread=None, actor="alice")
        supervisor._spawn_supervisor(
            "job-1", "inner", {"input": {"text": "from the job"}}, door, RetryLevel.NEVER_REACHED
        )
        started.extend(_SUPERVISORS)
        return "submitted"

    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("submit")), step(tool_call("slow", "c2")), answer("the caller's answer"))
    job_model = platform.stores.script(answer("the job's answer"))
    outer = asyncio.create_task(_outer(platform, "submit", "slow"))
    await wait_reached(held.running, "the caller's second tool")
    assert job_model.sent == []
    held.released.set()

    assert await outer == "the caller's answer"
    await asyncio.gather(*started)
    assert platform.stores.lines()[-3:] == [
        ("ai", "the caller's answer"),
        ("human", "from the job"),
        ("ai", "the job's answer"),
    ]


async def test_two_calls_whose_tools_call_each_others_threads_are_ended_by_the_bound(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=1))
    both = asyncio.Barrier(2)

    @platform.app.tools.tool(force=True, name="meet")
    async def meet() -> str:
        """Return once both calls run."""
        await asyncio.wait_for(both.wait(), WAIT_TIMEOUT_S)
        return "met"

    await platform.saved_call("on_t", thread="t", checkpoint_provider=DURABLE)
    await platform.saved_call("on_u", thread="u", checkpoint_provider=DURABLE)
    runs = []

    async def started() -> bool:
        return not platform.stores.models

    for mine, other in (("t", "on_u"), ("u", "on_t")):
        platform.stores.script(
            step(tool_call("meet")), step(tool_call(other, "c2", input={"text": "nested"})), answer(f"{mine} went on")
        )
        runs.append(
            asyncio.create_task(
                platform.run(input={"text": "go"}, thread=mine, checkpoint_provider=DURABLE, tools=["meet", other])
            )
        )
        await poll_until(started)
    for _ in runs:
        platform.stores.script(answer("nested answer"))

    assert await asyncio.gather(*runs) == ["t went on", "u went on"]
    refused = {
        mine: "is still busy after 1 seconds: a call is still running on it" in platform.tool_lines(mine)[1]
        for mine in ("t", "u")
    }
    assert any(refused.values())
    for mine, other in (("t", "u"), ("u", "t")):
        assert (("human", "nested") in platform.stores.lines(other)) is not refused[mine]


_OWN_PAUSE = "thread n holds a paused call of this run: give it another thread, or none"


async def _two_calls_side_by_side(platform: AskingPlatform, first: Any, second: Any) -> None:
    """A call on thread ``t`` whose one step makes two calls of a saved call on thread ``n``, paused: the first call's
    model answers ``first``; the second call is made once the first left the thread and answers ``second``."""
    await platform.saved_call("inner", thread="n", checkpoint_provider=DURABLE, tools=["ask"])

    async def first_ended() -> bool:
        if DURABLE not in platform.stores.savers or ("human", "one") not in platform.stores.lines("n"):
            return False
        return await platform.stores.redis.get(drive_key("n")) is None

    @platform.app.tools.tool(force=True, name="late_inner", meta={TOOL_META_PAUSES: True})
    async def late_inner() -> Any:
        """Make the saved call once the other call of the step left the thread."""
        await poll_until(first_ended)
        platform.stores.script(second)
        return await platform.app.tools.run_tool("inner", {"input": {"text": "two"}})

    platform.stores.script(step(tool_call("inner", "c1", input={"text": "one"}), tool_call("late_inner", "c2")))
    platform.stores.script(first)
    assert isinstance(await _outer(platform, "inner", "late_inner"), SuspendedInteraction)


async def test_a_call_on_the_thread_its_own_run_paused_is_refused_and_the_run_ends_on_its_answer(
    platform: AskingPlatform,
) -> None:
    await _two_calls_side_by_side(platform, step(ask_call("n1")), answer("never asked for"))

    [question] = await platform.questions()
    assert await platform.standing() == [question]
    assert _OWN_PAUSE in platform.tool_lines("t")[1]
    assert [text for kind, text in platform.stores.lines("n") if kind == "human"] == ["one"]
    platform.stores.models.clear()
    platform.stores.script(answer("inner done"))
    platform.stores.script(answer("outer done"))

    await platform.answer(question, "blue")

    assert await platform.waiting_outcomes() == [("finished", "outer done")]
    first, second = platform.tool_lines("t")
    assert first == "inner done"
    assert _OWN_PAUSE in second
    assert (await platform.live_steps("t"), await platform.live_steps("n")) == ([], [])


async def test_a_call_that_pauses_after_its_runs_other_call_on_the_thread_answered_is_not_refused(
    platform: AskingPlatform,
) -> None:
    await _two_calls_side_by_side(platform, answer("inner one"), step(ask_call("n1")))

    [question] = await platform.questions()
    assert await platform.standing() == [question]
    assert platform.tool_lines("t")[0] == "inner one"
    platform.stores.script(answer("inner two"))
    platform.stores.script(answer("outer done"))
    await platform.answer(question, "blue")

    assert platform.tool_lines("t") == ["inner one", "inner two"]
    assert await platform.waiting_outcomes() == [("finished", "outer done")]


async def test_another_runs_call_on_the_thread_takes_the_paused_run_down(platform: AskingPlatform) -> None:
    await _two_calls_side_by_side(platform, step(ask_call("n1")), answer("never asked for"))
    platform.stores.models.clear()
    platform.stores.script(answer("the later call's answer"))

    assert await platform.run("inner", input={"text": "another run"}) == "the later call's answer"

    assert await platform.standing() == []
    assert (await platform.live_steps("t"), await platform.live_steps("n")) == ([], [])
