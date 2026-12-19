"""The one wait of a call on a paused thread, over the platform's own record of the paused run's questions: a call that
is refused ends nothing, and one that is not goes on only once no step of the thread stands."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.interactions import SuspendedInteraction
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.interactions import kill, reaper
from tai42_skeleton.operations.model_call.names import pause_thread_key, stored_thread_name
from tai42_skeleton.operations.model_call.pause import resume_tool, thread_wait
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_THREAD_KEY = pause_thread_key(DURABLE, stored_thread_name("alice", "t"))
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
    monkeypatch.setattr(thread_wait, "interactions_settings", lambda: horizon)
    [paused_step] = await pause_index().live_steps(_THREAD_KEY)
    async with pause_index().claim(_THREAD_KEY, paused_step):
        model, later = _later_call(platform)
        with pytest.raises(ToolError) as raised:
            await later
    assert str(raised.value) == "thread t is still being resumed after 1 seconds"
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
    assert await pause_index().live_steps(pause_thread_key(DURABLE, stored_thread_name("alice", "n"))) == []


async def test_a_give_up_that_failed_once_is_waited_for_and_its_cause_stands_in_the_questions_place(
    platform: AskingPlatform, waits: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    end_failed, gave_up = resume_tool.end_failed, []

    async def _fails_once(*arguments: Any, **named: Any) -> Any:
        gave_up.append(named["cause"])
        if len(gave_up) == 1:
            raise ConnectionError("the thread's store is out of reach")
        return await end_failed(*arguments, **named)

    async def _never_driven(_interaction_id: str, _value: Any) -> Any:
        raise ConnectionError("the pause index is out of reach")

    monkeypatch.setattr(resume_tool, "end_failed", _fails_once)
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
