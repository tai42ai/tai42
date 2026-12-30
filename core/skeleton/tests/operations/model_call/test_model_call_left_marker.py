"""A pause's marker left in a thread: the next call on the thread ends it before its model reads it, whatever left it,
and a resume that fails before its loop leaves the answers given in their places."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph import START, MessagesState, StateGraph
from tai42_contract.interactions import (
    SUSPENDED_INTERACTION_MARKER_KEY,
    MalformedParkMarkerError,
    RunFailed,
    SuspendedInteraction,
)
from tai42_kit.interactions.park_marker import read_suspended_interaction_marker, suspended_interaction_marker
from tai42_kit.llm.loop import INTERRUPTED_TOOL_RESULT
from tai42_kit.llm.thread_write import write_thread_messages
from tai42_kit.time_testing import poll_until, wait_reached

from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.errors import UsageMissingError
from tai42_skeleton.operations.model_call.names import stored_thread_name
from tai42_skeleton.operations.model_call.pause import takedown
from tai42_skeleton.operations.model_call.pause.errors import PauseExpiryExceedsRetentionError
from tai42_skeleton.operations.model_call.pause.middleware import PauseMiddleware
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import answer
from ._rig import DURABLE, Rig, RigTool, asking_tool, rig_bound

_ENDED = "withdrawn: no answer had reached this point of the conversation when a later call went on"

_THREAD: Any = {"configurable": {"thread_id": stored_thread_name("alice", "t")}}


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    async def _withdraw(_interaction_id: str) -> str:
        return "pruned"

    monkeypatch.setattr(takedown, "withdraw_left_question", _withdraw)
    with rig_bound(monkeypatch) as bound:
        bound.tools.add(asking_tool("q1"))
        yield bound


def _calls(*names: str, usage: tuple[int, int] | None = (3, 2)) -> AIMessage:
    """A model step that calls each of ``names``, its call id the name."""
    return answer(tool_calls=[{"id": name, "name": name, "args": {}} for name in names], usage=usage)


async def _call(rig: Rig, text: str, *, provider: str = DURABLE, **arguments: Any) -> Any:
    return await rig.call(input={"text": text}, thread="t", checkpoint_provider=provider, **arguments)


async def _read_by_the_next_call(rig: Rig, **arguments: Any) -> dict[str, Any]:
    """What the next call's model reads of each tool call, by its id; the call's own input is the last it reads."""
    model = rig.script(answer("went on"))
    assert await _call(rig, "next", **arguments) == "went on"
    [sent] = model.sent
    assert isinstance(sent[-1], HumanMessage)
    places = [message for message in sent if isinstance(message, ToolMessage)]
    assert len({place.tool_call_id for place in places}) == len(places)
    return {place.tool_call_id: place.content for place in places}


async def _thread_left_with(rig: Rig, content: str, *, provider: str) -> None:
    """A thread whose last line is ``ask``'s result, ``content``, its worker lost before it did anything more."""

    def _written(state: MessagesState) -> dict[str, Any]:
        return {}

    graph = StateGraph(MessagesState)
    graph.add_node("written", _written)
    graph.add_edge(START, "written")
    writer = graph.compile(checkpointer=await thread_store.thread_saver(provider))
    asked = [HumanMessage("ask me"), _calls("ask"), ToolMessage(content, tool_call_id="ask", name="ask")]
    await write_thread_messages(writer, _THREAD, asked)


async def test_a_pause_whose_step_carried_no_usage_figures(rig: Rig) -> None:
    rig.script(_calls("ask", usage=None))
    with pytest.raises(UsageMissingError):
        await _call(rig, "ask me", tools=["ask"])

    assert await _read_by_the_next_call(rig) == {"ask": _ENDED}


async def test_a_question_whose_deadline_outlives_the_thread(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: datetime.now(UTC))
    rig.script(_calls("ask"))
    with pytest.raises(PauseExpiryExceedsRetentionError):
        await _call(rig, "ask me", tools=["ask"])

    assert await _read_by_the_next_call(rig) == {"ask": _ENDED}


async def test_a_call_stopped_between_its_tools_result_and_its_pause(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    reached = asyncio.Event()
    pausing = PauseMiddleware.abefore_model

    async def _held(self: PauseMiddleware, state: Any, runtime: Any) -> Any:
        if isinstance(state["messages"][-1], ToolMessage):
            reached.set()
            await asyncio.Event().wait()
        return await pausing(self, state, runtime)

    monkeypatch.setattr(PauseMiddleware, "abefore_model", _held)
    rig.script(_calls("ask"))
    running = asyncio.create_task(_call(rig, "ask me", tools=["ask"]))
    await wait_reached(reached, "the call")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert await _read_by_the_next_call(rig) == {"ask": _ENDED}


async def _stopped_while_another_tool_ran(rig: Rig) -> str:
    """Stop a call whose step asked while its ``slow`` tool still ran; the checkpoint its thread stands at."""

    async def _endless() -> None:
        await asyncio.Event().wait()

    rig.tools.add(RigTool(name="slow", run=_endless))
    rig.script(_calls("ask", "slow"))
    running = asyncio.create_task(_call(rig, "ask me", tools=["ask", "slow"]))

    async def asked() -> bool:
        latest = rig.savers[DURABLE].get_tuple(_THREAD) if DURABLE in rig.savers else None
        return latest is not None and any(
            channel == "messages" and isinstance(value, list) and isinstance(value[-1], ToolMessage)
            for _task, channel, value in latest.pending_writes or []
        )

    await poll_until(asked)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    latest = rig.savers[DURABLE].get_tuple(_THREAD)
    assert latest is not None
    return latest.checkpoint["id"]


@pytest.mark.parametrize("named", [False, True])
async def test_a_call_stopped_while_another_tool_of_the_step_still_ran(rig: Rig, named: bool) -> None:
    latest = await _stopped_while_another_tool_ran(rig)

    point = {"checkpoint": latest} if named else {}
    assert await _read_by_the_next_call(rig, **point) == {"ask": _ENDED, "slow": INTERRUPTED_TOOL_RESULT}


async def test_an_earlier_checkpoint_of_a_stopped_call_is_read_as_its_record_holds_it(rig: Rig) -> None:
    stopped_at = await _stopped_while_another_tool_ran(rig)
    await _read_by_the_next_call(rig)

    read = await _read_by_the_next_call(rig, checkpoint=stopped_at)
    assert read == {"ask": INTERRUPTED_TOOL_RESULT, "slow": INTERRUPTED_TOOL_RESULT}


@pytest.mark.parametrize("provider", [DURABLE, "memory"])
async def test_a_marker_left_by_a_lost_worker(rig: Rig, provider: str) -> None:
    marker = suspended_interaction_marker(
        "q1", None, "model_call_resume", interaction_ids=["q1"], caller_interaction_ids=[]
    )
    await _thread_left_with(rig, json.dumps(marker), provider=provider)

    assert await _read_by_the_next_call(rig, provider=provider) == {"ask": _ENDED}


async def test_a_malformed_marker_is_read_as_the_error_the_pause_gives_it(rig: Rig) -> None:
    content = json.dumps({SUSPENDED_INTERACTION_MARKER_KEY: {"interaction_id": "q1"}})
    with pytest.raises(MalformedParkMarkerError) as malformed:
        read_suspended_interaction_marker(content)
    await _thread_left_with(rig, content, provider=DURABLE)

    assert await _read_by_the_next_call(rig) == {"ask": str(malformed.value)}


async def test_a_checkpoint_at_a_point_where_the_thread_stood_paused(rig: Rig) -> None:
    rig.script(_calls("ask"))
    assert isinstance(await _call(rig, "ask me", tools=["ask"]), SuspendedInteraction)
    paused_at = rig.savers[DURABLE].get_tuple(_THREAD)
    assert paused_at is not None
    rig.script(answer("blue it is"))
    assert await resume_model_call("q1", "blue") == "blue it is"

    point = paused_at.checkpoint["id"]
    assert await _read_by_the_next_call(rig, checkpoint=point) == {"ask": _ENDED}


async def test_a_finished_tools_result_beside_a_left_marker_stands(rig: Rig) -> None:
    rig.tools.add(RigTool(name="clock", run=lambda: "noon"))
    rig.script(_calls("clock", "ask", usage=None))
    with pytest.raises(UsageMissingError):
        await _call(rig, "ask me", tools=["ask", "clock"])

    assert await _read_by_the_next_call(rig) == {"clock": "noon", "ask": _ENDED}


async def test_a_resume_that_fails_before_its_loop_leaves_the_answer_given(rig: Rig) -> None:
    rig.script(_calls("ask"))
    assert isinstance(await _call(rig, "ask me", tools=["ask"]), SuspendedInteraction)
    del rig.tools.tools["ask"]
    assert isinstance(await resume_model_call("q1", "blue"), RunFailed)

    assert await _read_by_the_next_call(rig) == {"ask": "blue"}
