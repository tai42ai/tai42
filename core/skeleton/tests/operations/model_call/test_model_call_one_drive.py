"""One drive of a thread at a time: a call that finds another call running on its thread waits for that drive's end,
then goes on from what it left, over the thread's drive lease on the model call's Redis."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.interactions.park_index import LeaseLostError
from tai42_kit.time_testing import poll_until, wait_reached

from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadDriveLostError
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import LEFT_PAUSE_END
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.utils import redis_lease

from ..._fakes.scripted_chat import ScriptedChatModel, answer, call
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool, Rig, asking_tool, drive_key, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.fixture
def held(rig: Rig) -> HeldTool:
    held = HeldTool()
    rig.tools.add(held.tool)
    rig.tools.add(asking_tool("q1"))
    return held


def _running(rig: Rig, text: str, *steps: Any) -> tuple[ScriptedChatModel, asyncio.Task[Any]]:
    """A call on thread ``t`` with input ``text``, running: the model it asks, answering ``steps``, and its task."""
    model = rig.script(*steps)
    arguments: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE, "tools": ["slow", "ask"]}
    return model, asyncio.create_task(rig.call(input={"text": text}, **arguments))


async def _settled() -> None:
    """Let every task that can go on now do so."""
    for _ in range(200):
        await asyncio.sleep(0)


async def test_a_call_waits_for_the_drive_running_on_its_thread_and_follows_it(rig: Rig, held: HeldTool) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    model, second = _running(rig, "second", answer("second answer"))
    await _settled()
    assert model.sent == []
    held.released.set()

    assert await first == "first answer"
    assert await second == "second answer"
    assert rig.lines() == [
        ("human", "first"),
        ("ai", ""),
        ("tool", "slow done"),
        ("ai", "first answer"),
        ("human", "second"),
        ("ai", "second answer"),
    ]


async def test_a_call_that_pauses_after_the_drive_before_it_resumes_with_its_own_answer(
    rig: Rig, held: HeldTool
) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    _, second = _running(rig, "second", call("ask", "c2"))
    await _settled()
    held.released.set()
    assert await first == "first answer"
    assert isinstance(await second, SuspendedInteraction)

    resumed = rig.script(answer("second answer"))
    assert await resume_model_call("q1", "blue") == "second answer"
    assert len(resumed.sent) == 1
    assert rig.lines()[-3:] == [("ai", ""), ("tool", "blue"), ("ai", "second answer")]


@pytest.fixture
def refreshed_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refresh a held thread's lease every few milliseconds."""
    settings = SimpleNamespace(thread_lease_seconds=60, thread_lease_refresh_seconds=0.005)
    monkeypatch.setattr(thread_lease, "model_call_settings", lambda: settings)


_LOST = (
    "the model call lost its hold on thread {} while running (its lease expired or another worker took it); what it "
    "wrote stands in the thread"
)


async def test_past_the_horizon_a_call_waiting_on_a_running_drive_is_refused_and_writes_nothing(
    rig: Rig, held: HeldTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=1))
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    before = rig.lines()
    model, second = _running(rig, "second")
    with pytest.raises(ThreadBusyError) as raised:
        await second
    assert str(raised.value) == "thread t is still busy after 1 seconds: a call is still running on it"
    assert model.sent == []
    assert rig.lines() == before

    held.released.set()
    assert await first == "first answer"


async def test_a_cancelled_waiting_call_takes_nothing_and_a_cancelled_drive_releases_the_thread(
    rig: Rig, held: HeldTool
) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    holder = await rig.redis.get(drive_key("t"))
    assert holder is not None
    _, second = _running(rig, "second")
    await _settled()
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert await rig.redis.get(drive_key("t")) == holder

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await rig.redis.get(drive_key("t")) is None
    _, third = _running(rig, "third", answer("third answer"))
    assert await third == "third answer"


async def test_a_lost_thread_lease_ends_the_drive_failed_and_lands_nothing_more(
    rig: Rig, held: HeldTool, refreshed_at_once: None
) -> None:
    model, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    await rig.redis.set(drive_key("t"), "another worker")
    with pytest.raises(ThreadDriveLostError) as raised:
        await first
    assert (raised.value.status, str(raised.value)) == (503, _LOST.format("t"))
    assert len(model.sent) == 1
    assert rig.lines() == [("human", "first"), ("ai", "")]
    assert await rig.redis.get(drive_key("t")) == "another worker"


async def test_a_resume_drives_under_the_thread_lease_and_lands_nothing_when_it_is_lost(
    rig: Rig, held: HeldTool, refreshed_at_once: None
) -> None:
    _, first = _running(rig, "first", call("ask"))
    assert isinstance(await first, SuspendedInteraction)
    assert await rig.redis.get(drive_key("t")) is None
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    rig.script(call("slow", "c2"), answer("first answer"))
    resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(held.running, "the resumed run's tool")
    await rig.redis.delete(drive_key("t"))
    with pytest.raises(ThreadDriveLostError):
        await resumed

    assert await pause_index().live_steps(entry["thread_key"]) == [entry["superstep_id"]]
    assert await pause_index().read_resolution(entry["thread_key"], entry["superstep_id"]) is None
    held.released.set()
    rig.script(answer("first answer"))
    assert await resume_model_call("q1", "blue") == "first answer"


async def test_a_resume_that_never_gets_its_thread_lands_nothing(
    rig: Rig, held: HeldTool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, first = _running(rig, "first", call("ask"))
    assert isinstance(await first, SuspendedInteraction)
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=0))
    await rig.redis.set(drive_key("t"), "another worker", ex=60)
    rig.script()
    with pytest.raises(ThreadBusyError, match="a call is still running on it"):
        await resume_model_call("q1", "blue")

    await rig.redis.delete(drive_key("t"))
    rig.script(answer("first answer"))
    assert await resume_model_call("q1", "blue") == "first answer"


async def test_a_minted_thread_takes_no_lease(rig: Rig, held: HeldTool) -> None:
    rig.script(call("slow"), answer("done"))
    alone = asyncio.create_task(rig.call(input={"text": "hi"}, tools=["slow", "ask"], checkpoint_provider=None))
    await wait_reached(held.running, "the call's tool")
    assert await rig.redis.keys("model-call:thread-drive:*") == []
    held.released.set()
    assert await alone == "done"


async def test_a_release_that_fails_leaves_the_drives_own_end(
    rig: Rig, held: HeldTool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run = redis_lease.eval_script

    async def _release_fails(client: Any, script: str, *arguments: Any) -> Any:
        if "redis_lease:release" in script:
            raise ConnectionError("the model call's Redis is out of reach")
        return await run(client, script, *arguments)

    monkeypatch.setattr(redis_lease, "eval_script", _release_fails)
    _, first = _running(rig, "first", answer("first answer"))
    assert await first == "first answer"
    assert 0 < await rig.redis.pttl(drive_key("t")) <= 60_000
    assert "releasing failed; its TTL is the hard bound" in caplog.text


@pytest.fixture
async def platform(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, refreshed_at_once: None
) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _lost_while_a_tool_runs(platform: AskingPlatform, running: asyncio.Task[Any], held: HeldTool) -> None:
    """Take thread ``t``'s hold from the drive ``running`` while its ``slow`` tool runs, the step's other call back."""
    await wait_reached(held.running, "the drive's slow tool")
    assert DURABLE in platform.stores.savers
    thread: Any = {"configurable": {"thread_id": stored_thread_name("alice", "t")}}

    async def other_call_back() -> bool:
        latest = platform.stores.savers[DURABLE].get_tuple(thread)
        return latest is not None and any(
            channel == "messages" and isinstance(value, list) and isinstance(value[-1], ToolMessage)
            for _task, channel, value in latest.pending_writes or []
        )

    await poll_until(other_call_back)
    await platform.stores.redis.delete(drive_key("t"))
    with pytest.raises(Exception, match="lost its hold on thread"):
        await running
    held.released.set()


async def _answered(platform: AskingPlatform, tool: str, *steps: Any) -> tuple[str, asyncio.Task[Any], HeldTool]:
    """A call on thread ``t`` paused on a question and answered, its resumed model answering ``steps``: the question,
    the resume running and the ``slow`` tool it holds at."""
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(ask_call("c1")))
    await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=list({"ask", "slow", tool}))
    [question] = await platform.questions()
    platform.stores.script(*steps)
    return question, asyncio.create_task(platform.answer(question, "blue")), held


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_resume_that_loses_its_thread_leaves_its_question_for_the_redelivery_to_pause_on(
    platform: AskingPlatform,
) -> None:
    first, resumed, held = await _answered(platform, "ask", step(ask_call("c2"), tool_call("slow", "c3")))
    await _lost_while_a_tool_runs(platform, resumed, held)
    [second] = await platform.standing()

    platform.stores.script()
    await platform.redeliver_resume(first)
    assert await platform.standing() == [second]
    assert len(await platform.live_steps("t")) == 1
    assert await platform.waiting_outcomes() == []

    platform.stores.script(answer("done at last"))
    await platform.answer(second, "red")
    assert await platform.waiting_outcomes() == [("finished", "done at last")]
    assert await platform.live_steps("t") == []


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
@pytest.mark.parametrize("nested_ends_first", [False, True])
async def test_a_resume_that_loses_its_thread_leaves_its_chained_call_for_the_redelivery_to_pause_on(
    platform: AskingPlatform, nested_ends_first: bool
) -> None:
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    nested_call = tool_call("nested", "c2", input={"text": "ask"})
    platform.stores.models.clear()
    first, resumed, held = await _answered(platform, "nested", step(nested_call, tool_call("slow", "c3")))
    platform.stores.script(step(ask_call("n1")))
    await _lost_while_a_tool_runs(platform, resumed, held)
    [question] = await platform.standing()

    platform.stores.script(answer("nested done"))
    if nested_ends_first:
        with pytest.raises(Exception, match="no model call pause entry"):
            await platform.answer(question, "red")
        platform.stores.script()
        await platform.redeliver_resume(first)
        platform.stores.script(answer("outer done"))
        await platform.redeliver_resume(question)
    else:
        nested = platform.stores.models.pop()
        platform.stores.script()
        await platform.redeliver_resume(first)
        platform.stores.models.append(nested)
        platform.stores.script(answer("outer done"))
        await platform.answer(question, "red")

    assert await platform.waiting_outcomes() == [("finished", "outer done")]
    assert await platform.live_steps("t") == []


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_first_call_that_loses_its_thread_withdraws_its_question_and_the_next_call_ends_its_pause(
    platform: AskingPlatform,
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(ask_call("c1"), tool_call("slow", "c2")))
    on_t: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE}
    running = asyncio.create_task(platform.run(input={"text": "go"}, tools=["ask", "slow"], **on_t))
    await _lost_while_a_tool_runs(platform, running, held)

    assert len(await platform.questions()) == 1
    assert await platform.standing() == []
    platform.stores.script(answer("went on"))
    assert await platform.run(input={"text": "next"}, **on_t) == "went on"
    assert LEFT_PAUSE_END in platform.tool_lines("t")


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_failed_resume_that_lost_its_step_leaves_its_question_for_the_redelivery_to_pause_on(
    platform: AskingPlatform,
) -> None:
    index = pause_index()
    thread = thread_key(DURABLE, stored_thread_name("alice", "t"))

    @platform.app.tools.tool(force=True, name="seize")
    async def seize() -> str:
        """Take the resumed step's lease as another worker does."""
        [resumed_step] = await index.live_steps(thread)
        await platform.stores.redis.set(index.lease_key(thread, resumed_step), "another worker")
        return "seized"

    without_figures = answer(tool_calls=[ask_call("c2"), tool_call("seize", "c3")], usage=None)
    first, resumed, _held = await _answered(platform, "seize", without_figures)
    with pytest.raises(LeaseLostError):
        await resumed
    [second] = await platform.standing()

    [resumed_step] = await index.live_steps(thread)
    await platform.stores.redis.delete(index.lease_key(thread, resumed_step))
    platform.stores.script()
    await platform.redeliver_resume(first)
    platform.stores.script(answer("done at last"))
    await platform.answer(second, "red")
    assert await platform.waiting_outcomes() == [("finished", "done at last")]
