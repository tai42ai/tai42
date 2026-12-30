"""The one wait of a call on a paused thread, over the platform's own record of the paused run's questions: a call that
is refused ends nothing, and one that is not goes on only once no step of the thread stands."""

from __future__ import annotations

import asyncio
import contextvars
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.exceptions.exceptions import TurnTimeoutError
from tai42_skeleton.interactions import kill, reaper
from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import driver, resume_tool, takedown, thread_wait
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.tools import turn_budget

from ..._fakes.run_index_store import RecordingRunIndexStore, install_run_index_store
from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool, drive_key

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_THREAD_KEY = thread_key(DURABLE, stored_thread_name("alice", "t"))
_WITHDRAWN = f"withdrawn: {thread_wait.LATER_CALL_CAUSE}"
_BLUE = '{"answer": "blue", "reply_to": null, "params": null}'


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    """The platform, a waiting call reading its thread again every few milliseconds."""
    monkeypatch.setattr(thread_wait, "_READ_INTERVAL_SECONDS", 0.005)
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Set once a later call reads that the platform still holds a park of the paused run."""
    read, seen = thread_wait.open_run_parks, asyncio.Event()

    async def _reading(run_delivery_id: str) -> list[str]:
        held = await read(run_delivery_id)
        if held:
            seen.set()
        return held

    monkeypatch.setattr(thread_wait, "open_run_parks", _reading)
    return seen


async def _paused_on_a_question(platform: AskingPlatform, *tools: str) -> str:
    """A call on thread ``t`` paused on a person's question; the question's id."""
    platform.stores.script(step(ask_call("c1")))
    paused = await platform.run(
        input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", *tools]
    )
    assert isinstance(paused, SuspendedInteraction)
    return paused.interaction_id


def _later_call(platform: AskingPlatform) -> tuple[ScriptedChatModel, asyncio.Task[Any]]:
    """A second call on thread ``t``, running: the model it asks and its task."""
    model = platform.stores.script(answer("the later call's answer"))
    task = asyncio.create_task(platform.run(input={"text": "and now?"}, thread="t", checkpoint_provider=DURABLE))
    return model, task


async def test_a_takedown_a_drive_holds_off_is_waited_for_until_the_drive_ends(
    platform: AskingPlatform, waits: asyncio.Event
) -> None:
    question = await _paused_on_a_question(platform)
    [paused_step] = await pause_index().live_steps(_THREAD_KEY)
    async with pause_index().claim(_THREAD_KEY, paused_step):
        model, later = _later_call(platform)
        await wait_reached(waits, "the wait for the owed kill")
        assert await platform.standing() == []
        assert model.sent == []
        assert await pause_index().live_steps(_THREAD_KEY) == [paused_step]

    owed = await platform.store.read_kill_due(platform.redis, question)
    assert owed is not None
    await kill.redeliver_kill(platform.store, owed)

    assert await later == "the later call's answer"
    assert platform.tool_lines("t") == [_WITHDRAWN]


async def test_a_resume_that_drives_is_waited_for(platform: AskingPlatform, waits: asyncio.Event) -> None:
    driving, released = asyncio.Event(), asyncio.Event()

    @platform.app.tools.tool(force=True, name="slow")
    async def slow() -> str:
        """Run until released."""
        driving.set()
        await park_until(released)
        return "done"

    question = await _paused_on_a_question(platform, "slow")
    platform.stores.script(step(tool_call("slow", "c2")), answer("blue it is"))
    answered = asyncio.create_task(platform.answer(question, "blue"))
    await wait_reached(driving, "the resumed run's tool call")
    model, later = _later_call(platform)
    await wait_reached(waits, "the wait for the resume")
    assert model.sent == []
    released.set()

    assert await later == "the later call's answer"
    await answered
    assert platform.tool_lines("t") == [_BLUE, "done"]
    assert [m.text for m in model.sent[0] if m.type == "ai"][-1] == "blue it is"
    assert await platform.waiting_outcomes() == [("finished", "blue it is")]


async def test_an_answered_resume_that_does_not_drive_yet_is_waited_for(
    platform: AskingPlatform, waits: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    resume, fired, released = resume_tool.resume_model_call, asyncio.Event(), asyncio.Event()

    async def _held_off(interaction_id: str, value: Any) -> Any:
        fired.set()
        await park_until(released)
        return await resume(interaction_id, value)

    monkeypatch.setattr(resume_tool, "resume_model_call", _held_off)
    question = await _paused_on_a_question(platform)
    answered = asyncio.create_task(platform.answer(question, "blue"))
    await wait_reached(fired, "the answer's resume")
    model, later = _later_call(platform)
    await wait_reached(waits, "the wait for the owed resume")
    assert model.sent == []
    platform.stores.script(answer("blue it is"))
    released.set()

    assert await later == "the later call's answer"
    await answered
    assert platform.tool_lines("t") == [_BLUE]
    assert [m.text for m in model.sent[0] if m.type == "ai"][-1] == "blue it is"


async def test_a_run_that_pauses_again_while_waited_for_is_taken_down_at_the_next_read(
    platform: AskingPlatform, waits: asyncio.Event
) -> None:
    driving, released = asyncio.Event(), asyncio.Event()

    @platform.app.tools.tool(force=True, name="slow")
    async def slow() -> str:
        """Run until released."""
        driving.set()
        await park_until(released)
        return "done"

    question = await _paused_on_a_question(platform, "slow")
    platform.stores.script(step(tool_call("slow", "c2")), step(ask_call("c3")))
    answered = asyncio.create_task(platform.answer(question, "blue"))
    await wait_reached(driving, "the resumed run's tool call")
    _model, later = _later_call(platform)
    await wait_reached(waits, "the wait for the resume")
    released.set()

    assert await later == "the later call's answer"
    await answered
    assert len(await platform.questions()) == 2
    assert await platform.standing() == []
    assert platform.tool_lines("t") == [_BLUE, "done", _WITHDRAWN]


async def test_past_the_redelivery_horizon_the_call_is_refused_and_writes_nothing(
    platform: AskingPlatform, waits: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = await _paused_on_a_question(platform)
    horizon = platform.settings.model_copy(update={"idle_ttl_seconds": 1})
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: horizon)
    [paused_step] = await pause_index().live_steps(_THREAD_KEY)
    async with pause_index().claim(_THREAD_KEY, paused_step):
        model, later = _later_call(platform)
        with pytest.raises(ToolError) as raised:
            await later
    assert str(raised.value) == "thread t is still busy after 1 seconds: its paused run is still being resumed"
    assert waits.is_set()
    assert model.sent == []
    assert len(platform.tool_lines("t")) == 1
    assert _WITHDRAWN not in platform.tool_lines("t")

    owed = await platform.store.read_kill_due(platform.redis, question)
    assert owed is not None
    await kill.redeliver_kill(platform.store, owed)
    platform.stores.script(answer("went on"))
    await platform.run(input={"text": "again"}, thread="t", checkpoint_provider=DURABLE)
    assert platform.tool_lines("t") == [_WITHDRAWN]


@pytest.mark.parametrize(
    "refused",
    [{"input": {}}, {"input": {"text": "hi"}, "tools": ["nowhere"]}, {"input": {"text": "hi"}, "checkpoint": "none"}],
    ids=["empty input", "an unknown tool", "an unknown checkpoint"],
)
async def test_a_refused_call_takes_nothing_down(platform: AskingPlatform, refused: dict[str, Any]) -> None:
    question = await _paused_on_a_question(platform)
    platform.stores.script()
    with pytest.raises(ToolError):
        await platform.run(**{"thread": "t", "checkpoint_provider": DURABLE, **refused})
    assert await platform.standing() == [question]
    platform.stores.models.clear()
    platform.stores.script(answer("blue it is"))
    await platform.answer(question, "blue")
    assert platform.tool_lines("t") == [_BLUE]


async def test_a_nested_run_that_pauses_again_while_waited_for_is_taken_down_at_the_next_read(
    platform: AskingPlatform, waits: asyncio.Event
) -> None:
    driving, released = asyncio.Event(), asyncio.Event()

    @platform.app.tools.tool(force=True, name="slow")
    async def slow() -> str:
        """Run until released."""
        driving.set()
        await park_until(released)
        return "done"

    await platform.saved_call("nested", tools=["ask", "slow"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask them"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(step(tool_call("slow", "n2")), step(ask_call("n3")))
    answered = asyncio.create_task(platform.answer(question, "blue"))
    await wait_reached(driving, "the nested run's tool call")
    model, later = _later_call(platform)
    await wait_reached(waits, "the wait for the nested run's resume")
    assert model.sent == []
    released.set()

    assert await later == "the later call's answer"
    await answered
    assert len(await platform.questions()) == 2
    assert await platform.standing() == []
    assert platform.tool_lines("t") == [_WITHDRAWN]
    assert platform.tool_lines("n") == [_BLUE, "done", _WITHDRAWN]
    assert await pause_index().live_steps(thread_key(DURABLE, stored_thread_name("alice", "n"))) == []


async def test_a_give_up_that_failed_once_is_waited_for_and_its_cause_stands_in_the_questions_place(
    platform: AskingPlatform, waits: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_member_ends, gave_up = driver.write_member_ends, []

    async def _fails_once(thread_key: str, barrier: Any, cause: str, retention: Any) -> Any:
        gave_up.append(cause)
        if len(gave_up) == 1:
            raise ConnectionError("the thread's store is out of reach")
        return await write_member_ends(thread_key, barrier, cause, retention)

    async def _never_driven(_interaction_id: str, _value: Any) -> Any:
        raise ConnectionError("the pause index is out of reach")

    monkeypatch.setattr(driver, "write_member_ends", _fails_once)
    monkeypatch.setattr(resume_tool, "resume_model_call", _never_driven)
    question = await _paused_on_a_question(platform)
    with pytest.raises(ConnectionError, match="the pause index is out of reach"):
        await platform.answer(question, "blue")
    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()
    assert len(gave_up) == 1
    model, later = _later_call(platform)
    await wait_reached(waits, "the wait for the owed give-up")
    assert model.sent == []

    await platform.let_give_up_retry(question)
    await reaper.redeliver_due_continuations_once()

    assert await later == "the later call's answer"
    cause = (
        f"Resume of interaction '{question}' was abandoned: its answer was never driven within the redelivery horizon"
    )
    assert gave_up == [cause, cause]
    assert platform.tool_lines("t") == [f"withdrawn: {cause}"]
    assert await platform.waiting_outcomes() == [("failed", {"tai42:resume_abandoned": True})]


async def test_a_pause_landing_while_a_call_waited_is_ended_before_the_call_writes(platform: AskingPlatform) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("slow", "c1")), step(ask_call("c2")))
    first = asyncio.create_task(
        platform.run(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", "slow"])
    )
    await wait_reached(held.running, "the first call's tool")
    model, later = _later_call(platform)
    held.released.set()

    assert isinstance(await first, SuspendedInteraction)
    assert await later == "the later call's answer"
    assert await platform.standing() == []
    assert platform.tool_lines("t") == ["slow done", _WITHDRAWN]
    assert [m.type for m in model.sent[0]] == ["human", "ai", "tool", "ai", "tool", "human"]


async def test_the_wait_for_a_running_drive_runs_under_the_calls_budget(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("slow", "c1")), answer("the first answer"))
    first = asyncio.create_task(
        platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["slow"])
    )
    await wait_reached(held.running, "the first call's tool")
    before = platform.stores.lines()
    monkeypatch.setattr(turn_budget, "turn_settings", lambda: SimpleNamespace(timeout_seconds=0.2))
    model, later = _later_call(platform)
    with pytest.raises(TurnTimeoutError, match=r"^turn exceeded the 0\.2s turn timeout$"):
        await later
    assert model.sent == []
    assert platform.stores.lines() == before

    held.released.set()
    assert await first == "the first answer"


async def test_a_run_that_loses_its_thread_is_recorded_failed_with_its_text(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    refreshed = SimpleNamespace(thread_lease_seconds=60, thread_lease_refresh_seconds=0.005)
    monkeypatch.setattr(thread_lease, "model_call_settings", lambda: refreshed)
    runs = install_run_index_store(monkeypatch, RecordingRunIndexStore())
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("slow")))
    lost = asyncio.create_task(
        platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["slow"])
    )
    await wait_reached(held.running, "the call's tool")
    await platform.stores.redis.delete(drive_key("t"))
    with pytest.raises(ToolError, match=r"^the model call lost its hold on thread t while running"):
        await lost
    [end] = runs.terminals
    assert end["outcome"] == "error"
    assert "the model call lost its hold on thread t while running" in end["error"]


@pytest.fixture
def ending_at(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, int, Callable[[], Awaitable[Any]]], None]:
    """Stage the paused step's end inside the wait: ``end`` runs once, as the ``nth`` read of the index returns."""

    def _stage(read: str, nth: int, end: Callable[[], Awaitable[Any]]) -> None:
        index, calls = pause_index(), itertools.count(1)
        reading = getattr(index, read)

        async def _ended() -> None:
            await end()

        async def _read(*arguments: Any) -> Any:
            found = await reading(*arguments)
            if next(calls) == nth:
                await asyncio.create_task(_ended(), context=contextvars.Context())
            return found

        monkeypatch.setattr(index, read, _read)

    return _stage


@pytest.mark.parametrize("read", ["read_barrier", "read_entry"])
@pytest.mark.parametrize("end", ["answered", "asked again", "cancelled", "another later call"])
async def test_a_step_that_ends_between_the_waits_reads_is_a_step_that_ended(
    platform: AskingPlatform, ending_at: Callable[..., None], read: str, end: str
) -> None:
    question = await _paused_on_a_question(platform)

    async def _answered() -> None:
        platform.stores.models.insert(0, ScriptedChatModel([answer("blue it is")]))
        await platform.answer(question, "blue")

    async def _asked_again() -> None:
        platform.stores.models.insert(0, ScriptedChatModel([step(ask_call("c2"))]))
        await platform.answer(question, "blue")

    async def _taken_down() -> None:
        [standing] = await pause_index().live_steps(_THREAD_KEY)
        async with pause_index().claim(_THREAD_KEY, standing) as lease:
            await takedown.abort_step(lease, thread_wait.LATER_CALL_CAUSE)

    ends: dict[str, Callable[[], Awaitable[None]]] = {
        "answered": _answered,
        "asked again": _asked_again,
        "cancelled": lambda: platform.cancel(question),
        "another later call": _taken_down,
    }
    ending_at(read, 1, ends[end])
    _model, later = _later_call(platform)

    assert await later == "the later call's answer"
    places = {
        "answered": [_BLUE],
        "asked again": [_BLUE, _WITHDRAWN],
        "cancelled": ["withdrawn: cancelled"],
        "another later call": [_WITHDRAWN],
    }
    assert platform.tool_lines("t") == places[end]
    assert await pause_index().live_steps(_THREAD_KEY) == []


async def test_a_holder_that_uses_the_nested_calls_thread_again_after_its_end_goes_on_at_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    horizon = platform.settings.model_copy(update={"idle_ttl_seconds": 1})
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: horizon)
    await platform.saved_call("inner", thread="n", checkpoint_provider=DURABLE, tools=["ask"])
    platform.stores.script(step(tool_call("inner", input={"text": "one"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["inner"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("inner one"))
    platform.stores.script(step(tool_call("inner", "c2", input={"text": "two"})), answer("outer done"))
    platform.stores.script(answer("inner two"))

    await platform.answer(question, "blue")

    assert platform.tool_lines("t") == ["inner one", "inner two"]
    assert await platform.waiting_outcomes() == [("finished", "outer done")]


async def test_a_call_from_a_checkpoint_that_stands_when_its_turn_comes_runs_from_it(platform: AskingPlatform) -> None:
    platform.stores.script(answer("one"))
    await platform.run(input={"text": "first"}, thread="t", checkpoint_provider=DURABLE)
    kept = platform.stores.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_thread_name("alice", "t")}})
    assert kept is not None
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    platform.stores.script(step(tool_call("slow")), answer("two"))
    running = asyncio.create_task(
        platform.run(input={"text": "second"}, thread="t", checkpoint_provider=DURABLE, tools=["slow"])
    )
    await wait_reached(held.running, "the running call's tool")
    model = platform.stores.script(answer("three"))
    later = asyncio.create_task(
        platform.run(input={"text": "third"}, thread="t", checkpoint_provider=DURABLE, checkpoint=kept.checkpoint["id"])
    )
    held.released.set()

    assert await running == "two"
    assert await later == "three"
    assert [message.text for message in model.sent[0]] == ["first", "one", "third"]
