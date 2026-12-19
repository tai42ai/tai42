"""The delete of a thread's stored conversation beside its runs: a kill the platform delivers again after it writes
nothing into the thread, and a drive still running is waited for, so it writes nothing back after the delete."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.interactions import kill
from tai42_skeleton.operations.model_call import thread_lease, thread_store
from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadDeleteLostError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.thread_store import delete_call_thread, target_thread

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool, drive_key

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", DURABLE)
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def test_a_kill_delivered_again_ends_the_step_and_writes_no_thread(platform: AskingPlatform) -> None:
    thread = await target_thread("model_call", "alice", "t")
    assert thread.provider == DURABLE
    platform.stores.script(step(ask_call("c1")))
    paused = await platform.run(input={"text": "ask me"}, thread="t", tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    [paused_step] = await pause_index().live_steps(thread.key)
    async with pause_index().claim(thread.key, paused_step):
        await platform.cancel(paused.interaction_id)
        await delete_call_thread(thread)
        assert await pause_index().live_steps(thread.key) == [paused_step]
    owed = await platform.store.read_kill_due(platform.redis, paused.interaction_id)
    assert owed is not None

    await kill.redeliver_kill(platform.store, owed)

    assert await pause_index().live_steps(thread.key) == []
    assert await platform.store.read_kill_due(platform.redis, paused.interaction_id) is None
    assert list(platform.stores.savers[DURABLE].list(None)) == []

    model = platform.stores.script(answer("a new conversation"))
    await platform.run(input={"text": "hello"}, thread="t")
    assert [message.type for message in model.sent[0]] == ["human"]


async def _resume_held_in_its_tool(platform: AskingPlatform) -> tuple[HeldTool, asyncio.Task[None]]:
    """A paused run of thread ``t`` answered and resumed, held in its tool: the tool and the answer's task."""
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(ask_call("c1")))
    paused = await platform.run(input={"text": "ask me"}, thread="t", tools=["ask", "slow"])
    assert isinstance(paused, SuspendedInteraction)
    platform.stores.script(step(tool_call("slow", "c2")), answer("blue it is"))
    answered = asyncio.create_task(platform.answer(paused.interaction_id, "blue"))
    await wait_reached(held.running, "the resumed run's tool")
    return held, answered


async def test_a_delete_waits_for_a_running_resume_which_writes_nothing_back(platform: AskingPlatform) -> None:
    held, answered = await _resume_held_in_its_tool(platform)
    deleting = asyncio.create_task(delete_call_thread(await target_thread("model_call", "alice", "t")))
    for _ in range(200):
        await asyncio.sleep(0)
    held.released.set()
    await answered
    await deleting
    assert list(platform.stores.savers[DURABLE].list(None)) == []


async def test_a_delete_past_the_horizon_is_refused_and_deletes_nothing(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held, answered = await _resume_held_in_its_tool(platform)
    thread, before = await target_thread("model_call", "alice", "t"), platform.stores.lines()
    with monkeypatch.context() as patched:
        patched.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=1))
        with pytest.raises(ThreadBusyError) as raised:
            await delete_call_thread(thread)
    assert str(raised.value) == "thread t is still busy after 1 seconds: a call is still running on it"
    assert platform.stores.lines() == before
    held.released.set()
    await answered
    await delete_call_thread(thread)
    assert platform.stores.lines() == []


async def test_a_delete_that_loses_its_hold_says_so(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(thread_lease_seconds=60, thread_lease_refresh_seconds=0.005)
    monkeypatch.setattr(thread_lease, "model_call_settings", lambda: settings)

    async def _taken_meanwhile(*_arguments: Any, **_named: Any) -> None:
        await platform.stores.redis.set(drive_key("t"), "another worker")
        await asyncio.Event().wait()

    monkeypatch.setattr(thread_store, "delete_checkpoint_thread", _taken_meanwhile)
    with pytest.raises(ThreadDeleteLostError) as raised:
        await delete_call_thread(await target_thread("model_call", "alice", "t"))
    assert (raised.value.status, str(raised.value)) == (
        503,
        "the delete of thread t lost its hold on it (its lease expired or another worker took it): delete it again",
    )
