"""One drive of a thread at a time: a call that finds another call running on its thread waits for that drive's end,
then goes on from what it left, over the thread's drive lease on the model call's Redis."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import RunFailed, SuspendedInteraction, reset_drive_redelivery, set_drive_redelivery
from tai42_kit.interactions.park_index import LeaseLostError
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.errors import ThreadBusyError, ThreadDriveLostError
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.middleware import LEFT_PAUSE_END
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.utils import redis_lease

from ..._fakes.scripted_chat import ScriptedChatModel, answer, call
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._lost_drive import answered, cut_off, lost_while_a_tool_runs, other_call_back, refresh_at_once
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


@pytest.fixture
def waits_for_thread(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set once a call, its model taken, stands waiting for the release of the thread another call holds."""
    reached = asyncio.Event()
    wait_for_release = redis_lease._wait_for_release

    async def _reached(woken: asyncio.Event, seconds: float) -> None:
        reached.set()
        await wait_for_release(woken, seconds)

    monkeypatch.setattr(redis_lease, "_wait_for_release", _reached)
    return reached


async def test_a_call_waits_for_the_drive_running_on_its_thread_and_follows_it(
    rig: Rig, held: HeldTool, waits_for_thread: asyncio.Event
) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    model, second = _running(rig, "second", answer("second answer"))
    await wait_reached(waits_for_thread, "the second call's wait for the thread")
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
    rig: Rig, held: HeldTool, waits_for_thread: asyncio.Event
) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    _, second = _running(rig, "second", call("ask", "c2"))
    await wait_reached(waits_for_thread, "the second call's wait for the thread")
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
    refresh_at_once(monkeypatch)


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
    rig: Rig, held: HeldTool, waits_for_thread: asyncio.Event
) -> None:
    _, first = _running(rig, "first", call("slow"), answer("first answer"))
    await wait_reached(held.running, "the first call's tool")
    holder = await rig.redis.get(drive_key("t"))
    assert holder is not None
    _, second = _running(rig, "second")
    await wait_reached(waits_for_thread, "the second call's wait for the thread")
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


@contextlib.contextmanager
def _redelivered() -> Iterator[None]:
    """The platform's declaration, around a resume driven inside, that it redelivers the resume."""
    token = set_drive_redelivery(True)
    try:
        yield
    finally:
        reset_drive_redelivery(token)


async def test_a_resume_that_loses_its_thread_lease_ends_failed_and_its_answer_given_again_is_told_so(
    rig: Rig, held: HeldTool, refreshed_at_once: None
) -> None:
    _, first = _running(rig, "first", call("ask"))
    assert isinstance(await first, SuspendedInteraction)
    assert await rig.redis.get(drive_key("t")) is None
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    rig.script(call("slow", "c2"), answer("first answer"))
    with _redelivered():
        resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(held.running, "the resumed run's tool")
    lines = rig.lines()
    await rig.redis.delete(drive_key("t"))
    failed = await resumed

    assert isinstance(failed, RunFailed)
    stored = stored_thread_name("alice", "t")
    assert failed.outcome == {"status": "error", "error_type": "ThreadDriveLostError", "error": _LOST.format(stored)}
    assert await pause_index().live_steps(entry["thread_key"]) == []
    assert rig.lines()[: len(lines)] == lines
    held.released.set()
    model = rig.script(answer("first answer"))
    assert await resume_model_call("q1", "blue") == failed
    assert model.sent == []


async def test_a_resume_stopped_as_it_waits_for_its_thread_is_driven_when_its_answer_comes_again(
    rig: Rig, held: HeldTool, waits_for_thread: asyncio.Event
) -> None:
    _, first = _running(rig, "first", call("ask"))
    assert isinstance(await first, SuspendedInteraction)
    await rig.redis.set(drive_key("t"), "another worker", ex=60)
    rig.script()
    resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(waits_for_thread, "the resume's wait for the thread")
    resumed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resumed

    await rig.redis.delete(drive_key("t"))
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
    with _redelivered(), pytest.raises(ThreadBusyError, match="a call is still running on it"):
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


async def _ends_as_its_thread_is_lost(platform: AskingPlatform, resumed: asyncio.Task[Any], held: HeldTool) -> None:
    """Take thread ``t``'s hold from the resume ``resumed`` while its ``slow`` tool runs, the step's other call back."""
    await wait_reached(held.running, "the drive's slow tool")
    await other_call_back(platform)
    await platform.stores.redis.delete(drive_key("t"))
    await resumed
    held.released.set()


def _thread_lost(outcomes: list[tuple[str, Any]]) -> bool:
    """Whether ``outcomes`` is the one failed end of a run that lost its thread."""
    [(status, outcome)] = outcomes
    return (status, outcome["error_type"]) == ("failed", "ThreadDriveLostError")


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_resume_that_loses_its_thread_ends_failed_and_withdraws_its_question(
    platform: AskingPlatform,
) -> None:
    first, resumed, held = await answered(platform, "ask", step(ask_call("c2"), tool_call("slow", "c3")))
    await _ends_as_its_thread_is_lost(platform, resumed, held)

    assert len(await platform.questions()) == 2
    assert await platform.standing() == []
    assert await platform.live_steps("t") == []
    model = platform.stores.script(answer("went on"))
    await platform.redeliver_resume(first)
    assert model.sent == []
    assert _thread_lost(await platform.waiting_outcomes())


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_resume_that_loses_its_thread_ends_failed_and_its_chained_call_ends_on_its_own(
    platform: AskingPlatform,
) -> None:
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    nested_call = tool_call("nested", "c2", input={"text": "ask"})
    platform.stores.models.clear()
    _first, resumed, held = await answered(platform, "nested", step(nested_call, tool_call("slow", "c3")))
    platform.stores.script(step(ask_call("n1")))
    await _ends_as_its_thread_is_lost(platform, resumed, held)

    assert _thread_lost(await platform.waiting_outcomes())
    [question] = await platform.standing()
    assert await platform.live_steps("t") == []
    platform.stores.script(answer("nested done"))
    await platform.answer(question, "red")
    [nested_end] = await platform.ends("n")
    assert nested_end.value == "nested done"


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_first_call_that_loses_its_thread_withdraws_its_question_and_the_next_call_ends_its_pause(
    platform: AskingPlatform,
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(ask_call("c1"), tool_call("slow", "c2")))
    on_t: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE}
    running = asyncio.create_task(platform.run(input={"text": "go"}, tools=["ask", "slow"], **on_t))
    await lost_while_a_tool_runs(platform, running, held)

    assert len(await platform.questions()) == 1
    assert await platform.standing() == []
    platform.stores.script(answer("went on"))
    assert await platform.run(input={"text": "next"}, **on_t) == "went on"
    assert LEFT_PAUSE_END in platform.tool_lines("t")


@pytest.mark.usefixtures("preset_use_admitted", "access_control_off")
async def test_a_failed_resume_that_lost_its_step_ends_failed_at_the_redelivery_that_withdraws_its_question(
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
    first, resumed, _held = await answered(platform, "seize", without_figures)
    with pytest.raises(LeaseLostError):
        await resumed
    assert len(await platform.standing()) == 1

    [resumed_step] = await index.live_steps(thread)
    await platform.stores.redis.delete(index.lease_key(thread, resumed_step))
    platform.stores.script()
    await platform.redeliver_resume(first)
    [(status, outcome)] = await platform.waiting_outcomes()
    assert status == "failed"
    assert cut_off(outcome)
    assert await platform.standing() == []
