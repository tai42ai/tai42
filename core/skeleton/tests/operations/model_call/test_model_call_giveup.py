"""A paused step the platform gives up resuming: its thread written with what was answered and with the cause, its run
ended failed."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import ResumeBuffered, RunFailed, SuspendedInteraction
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import resume, resume_tool
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.pause.resume_tool import model_call_giveup_handler

from ..._fakes.scripted_chat import answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, Rig, RigTool, asking_tool, rig_bound

_FAILURE = ParkGiveUpFailure(
    outcome={"tai42:resume_abandoned": True},
    message="its answer was never driven",
    error_type="ResumeAbandoned",
    kind=ErrorKind.UNAVAILABLE,
    transport=True,
)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


async def _paused_on_two(rig: Rig) -> None:
    """A call on thread ``t`` paused on ``q1`` and ``q2``, the first answered."""
    rig.tools.add(asking_tool("q1"))
    rig.tools.add(RigTool(name="ask_again", run=asking_tool("q2").run, pauses=True))
    rig.script(
        answer(tool_calls=[{"id": "c1", "name": "ask", "args": {}}, {"id": "c2", "name": "ask_again", "args": {}}])
    )
    paused = await rig.call(input={"text": "two"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", "ask_again"])
    assert isinstance(paused, SuspendedInteraction)
    assert await resume_model_call("q1", "blue") == ResumeBuffered(remaining_ids=["q2"])


async def test_the_given_answer_and_the_cause_stand_in_the_members_places(rig: Rig) -> None:
    await _paused_on_two(rig)

    given_up = await model_call_giveup_handler("q2", _FAILURE)

    assert given_up is not None
    assert given_up.result == RunFailed(outcome={"tai42:resume_abandoned": True})
    stored_name = stored_thread_name("alice", "t")
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_name}})
    assert latest is not None
    messages = latest.checkpoint["channel_values"]["messages"]
    assert [m.content for m in messages if isinstance(m, ToolMessage)] == [
        "blue",
        "withdrawn: its answer was never driven",
    ]
    assert await pause_index().live_steps(thread_key(DURABLE, stored_name)) == []


async def test_a_step_given_up_ends_once_and_answers_a_redelivery_with_its_end(rig: Rig) -> None:
    await _paused_on_two(rig)
    first = await model_call_giveup_handler("q2", _FAILURE)
    again = await model_call_giveup_handler("q1", _FAILURE._replace(outcome={"another": "failure"}))
    assert first is not None
    assert again is not None
    assert again.result == first.result
    assert await resume_model_call("q2", "late") == first.result


async def test_a_question_of_another_driver_is_not_the_model_calls_to_end(rig: Rig) -> None:
    assert await model_call_giveup_handler("unknown", _FAILURE) is None


@pytest.fixture
async def platform(
    monkeypatch: pytest.MonkeyPatch, fake_redis: Any, preset_use_admitted: None, access_control_off: None
) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _holding_a_nested_question(platform: AskingPlatform) -> str:
    """A call on thread ``t`` holding a call on ``n`` paused on a person's question; the question's id."""
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    return question


async def _out_of_reach(*_arguments: Any, **_named: Any) -> Any:
    raise ConnectionError("out of reach")


async def test_a_give_up_on_a_resolved_chained_step_delivers_its_recorded_end_to_its_holder(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = await _holding_a_nested_question(platform)
    platform.stores.script(answer("nested done"))
    with monkeypatch.context() as patched:
        patched.setattr(resume, "fire_terminal_chain", _out_of_reach)
        with pytest.raises(ConnectionError):
            await platform.answer(question, "blue")
    platform.stores.script(answer("outer done"))

    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()

    assert platform.tool_lines("t") == ["nested done"]
    assert await platform.waiting_outcomes() == [("finished", "outer done")]


async def test_a_give_up_on_a_live_chained_step_records_its_failure_and_tells_its_holder(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = await _holding_a_nested_question(platform)
    with monkeypatch.context() as patched:
        patched.setattr(resume_tool, "resume_model_call", _out_of_reach)
        with pytest.raises(ConnectionError):
            await platform.answer(question, "blue")
    platform.stores.script(answer("went on without it"))

    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()

    [given_up] = await platform.ends("n")
    assert (given_up.resolution, given_up.value) == ("terminal", RunFailed(outcome=dict(_FAILURE.outcome)))
    assert given_up.chain is not None
    assert await platform.live_steps("n") == []
    assert platform.tool_lines("t") == [failed_outcome_text(_FAILURE.outcome)]
    assert await platform.waiting_outcomes() == [("finished", "went on without it")]


async def test_a_give_up_whose_holder_then_fails_ends_failed_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question = await _holding_a_nested_question(platform)
    with monkeypatch.context() as patched:
        patched.setattr(resume_tool, "resume_model_call", _out_of_reach)
        with pytest.raises(ConnectionError):
            await platform.answer(question, "blue")
    platform.stores.script(ConnectionError("the holder's provider is out of reach"))

    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()

    [(status, outcome)] = await platform.waiting_outcomes()
    assert (status, outcome.get("error_type")) == ("failed", "ProviderRefusalError")
    assert not await platform.store.continuation_due_present(platform.redis, question)
    assert await platform.live_steps("n") == []
    assert await platform.live_steps("t") == []
