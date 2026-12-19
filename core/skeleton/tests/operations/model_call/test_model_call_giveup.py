"""A paused step the platform gives up resuming: its thread written with what was answered and with the cause, its run
ended failed."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import ResumeBuffered, RunFailed, SuspendedInteraction
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure

from tai42_skeleton.operations.model_call.names import pause_thread_key, stored_thread_name
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.pause.resume_tool import model_call_giveup_handler

from ..._fakes.scripted_chat import answer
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
    assert await pause_index().live_steps(pause_thread_key(DURABLE, stored_name)) == []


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
