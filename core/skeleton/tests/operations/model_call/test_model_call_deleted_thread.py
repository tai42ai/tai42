"""The delete of a thread's stored conversation beside its runs: a kill the platform delivers again after it writes
nothing into the thread, and a drive still running, or a step's takedown writing the thread, is waited for, so it
writes nothing back after the delete, unless the delete runs inside it: that one is refused at once."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.presets import PresetBody
from tai42_kit.llm.checkpoint import delete_checkpoint_thread
from tai42_kit.time_testing import WAIT_TIMEOUT_S, wait_reached

from tai42_skeleton.app.root_task import spawn_root_task
from tai42_skeleton.interactions import kill
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call import operation, thread_lease, thread_store
from tai42_skeleton.operations.model_call.errors import (
    OwnCallsThreadDeleteError,
    ThreadBusyError,
    ThreadDeleteLostError,
)
from tai42_skeleton.operations.model_call.pause import resume, takedown
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.thread_lease import held_for_delete
from tai42_skeleton.operations.model_call.thread_store import delete_call_thread, target_thread, thread_saver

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


@pytest.mark.parametrize("baked", ["!ENV ${THREAD_STORE}", "!ENV ${UNSET_THREAD_STORE:memory}"], ids=["set", "default"])
async def test_a_delete_finds_the_store_a_saved_call_names_by_a_variable(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, baked: str
) -> None:
    monkeypatch.setenv("THREAD_STORE", "memory")
    await platform.saved_call("saved", checkpoint_provider=baked)

    async def _saved_body(_kind: str, _name: str) -> PresetBody:
        return PresetBody(base_tool="model_call", description="d", fixed_kwargs={"checkpoint_provider": baked})

    monkeypatch.setattr(thread_store, "active_target_candidate_body", _saved_body)
    platform.stores.script(answer("hello"))
    await platform.run("saved", input={"text": "hi"}, thread="t")
    assert list(platform.stores.savers["memory"].list(None)) != []

    thread = await target_thread("saved", "alice", "t")
    assert thread.provider == "memory"
    await delete_call_thread(thread)
    assert list(platform.stores.savers["memory"].list(None)) == []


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


def _deleted_as_a_takedown_writes(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> list[asyncio.Task[None]]:
    """Start the delete of thread ``t`` as a step's takedown is about to write it: the delete lands first unless the
    takedown holds the thread. Returns the delete's task once started."""
    deletes: list[asyncio.Task[None]] = []
    write = takedown.write_thread_messages

    async def _write(*arguments: Any, **named: Any) -> Any:
        deleting = asyncio.create_task(delete_call_thread(await target_thread("model_call", "alice", "t")))
        deletes.append(deleting)
        if not await platform.stores.redis.exists(drive_key("t")):
            await deleting
        return await write(*arguments, **named)

    monkeypatch.setattr(takedown, "write_thread_messages", _write)
    return deletes


async def _paused_on_t(platform: AskingPlatform) -> SuspendedInteraction:
    platform.stores.script(step(ask_call("c1")))
    paused = await platform.run(input={"text": "ask me"}, thread="t", tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    return paused


async def test_a_resumed_run_that_fails_as_a_delete_waits_leaves_the_thread_deleted(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    paused = await _paused_on_t(platform)

    async def _refused(*_arguments: Any) -> None:
        raise ConnectionError("the tools are out of reach")

    monkeypatch.setattr(resume, "build_loop_parts", _refused)
    deletes = _deleted_as_a_takedown_writes(platform, monkeypatch)
    await platform.answer(paused.interaction_id, "blue")

    [deleting] = deletes
    await deleting
    assert await platform.live_steps("t") == []
    assert list(platform.stores.savers[DURABLE].list(None)) == []


async def test_a_kill_landing_as_a_delete_waits_leaves_the_thread_deleted(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    paused = await _paused_on_t(platform)
    deletes = _deleted_as_a_takedown_writes(platform, monkeypatch)
    await platform.cancel(paused.interaction_id)

    [deleting] = deletes
    await deleting
    assert await platform.live_steps("t") == []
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


_OWN_CALL = "thread t is the thread of the call this delete runs inside: delete it once that call has ended"


def _deleting_tool(platform: AskingPlatform) -> None:
    """A tool ``forget`` that deletes ``alice``'s thread ``t``."""

    @platform.app.tools.tool(force=True, name="forget")
    async def forget() -> str:
        """Delete the thread."""
        await delete_call_thread(await target_thread("model_call", "alice", "t"))
        return "forgotten"


async def test_a_delete_made_inside_a_call_on_the_thread_is_refused_at_once(platform: AskingPlatform) -> None:
    _deleting_tool(platform)
    platform.stores.script(step(tool_call("forget")), answer("went on"))

    async with asyncio.timeout(WAIT_TIMEOUT_S):
        assert await platform.run(input={"text": "go"}, thread="t", tools=["forget"]) == "went on"

    [refusal] = platform.tool_lines("t")
    assert _OWN_CALL in refusal
    assert platform.stores.lines()[-1] == ("ai", "went on")


async def test_a_delete_made_inside_a_call_nested_in_the_threads_call_is_refused_at_once(
    platform: AskingPlatform,
) -> None:
    _deleting_tool(platform)
    await platform.saved_call("middle", thread="m", tools=["forget"])
    platform.stores.script(step(tool_call("middle", input={"text": "between"})), answer("went on"))
    platform.stores.script(step(tool_call("forget")), answer("the middle's answer"))

    async with asyncio.timeout(WAIT_TIMEOUT_S):
        assert await platform.run(input={"text": "go"}, thread="t", tools=["middle"]) == "went on"

    [refusal] = platform.tool_lines("m")
    assert _OWN_CALL in refusal
    assert platform.tool_lines("t") == ["the middle's answer"]


def test_a_refused_delete_of_ones_own_call_is_a_conflict() -> None:
    assert (OwnCallsThreadDeleteError("t").status, str(OwnCallsThreadDeleteError("t"))) == (409, _OWN_CALL)


async def test_a_delete_by_a_run_of_its_own_started_inside_the_call_waits_for_it(platform: AskingPlatform) -> None:
    held, started = HeldTool(), []

    @platform.app.tools.tool(force=True, name="submit")
    async def submit() -> str:
        """Start the delete as a run of its own."""

        async def _delete() -> None:
            await delete_call_thread(await target_thread("model_call", "alice", "t"))

        started.append(spawn_root_task(_delete()))
        return "submitted"

    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("submit")), step(tool_call("slow", "c2")), answer("went on"))
    outer = asyncio.create_task(platform.run(input={"text": "go"}, thread="t", tools=["submit", "slow"]))
    await wait_reached(held.running, "the call's second tool")
    for _ in range(200):
        await asyncio.sleep(0)
    [deleting] = started
    assert not deleting.done()
    held.released.set()
    assert await outer == "went on"
    await deleting
    assert list(platform.stores.savers[DURABLE].list(None)) == []


async def test_a_call_from_a_checkpoint_deleted_while_it_waits_is_refused_and_starts_no_thread(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform.stores.script(answer("kept"))
    await platform.run(input={"text": "remember this"}, thread="t")
    thread = await target_thread("model_call", "alice", "t")
    kept = platform.stores.savers[DURABLE].get_tuple({"configurable": {"thread_id": thread.stored_name}})
    assert kept is not None
    checkpoint = kept.checkpoint["id"]
    waiting, hold = asyncio.Event(), operation.thread_held_for_call

    def _waiting(held: Any) -> Any:
        waiting.set()
        return hold(held)

    monkeypatch.setattr(operation, "thread_held_for_call", _waiting)
    model = platform.stores.script(answer("without the history"))
    async with held_for_delete(thread):
        later = asyncio.create_task(platform.stores.call(input={"text": "go on"}, thread="t", checkpoint=checkpoint))
        await wait_reached(waiting, "the later call's wait for the thread")
        await delete_checkpoint_thread(await thread_saver(DURABLE), thread.stored_name, provider=DURABLE)
    with pytest.raises(BadRequestError) as raised:
        await later

    assert raised.value.message == f"checkpoint {checkpoint} is not a checkpoint of thread t"
    assert model.sent == []
    assert platform.stores.lines() == []
