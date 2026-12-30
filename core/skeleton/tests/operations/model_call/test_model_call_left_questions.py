"""The questions a model call stored and did not pause on: withdrawn where the call ends with neither an answer nor a
pause, on each such end, and left as they are where it pauses, where one was answered and where a nested run holds it.

The builtin ``ask`` stores each question in the platform's interactions store, which is read for what is left of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from tai42_contract.channels import ChannelDelivery, SendOutcome
from tai42_contract.interactions import (
    CallerAskLanding,
    SuspendedInteraction,
    caller_ask_no_landing_outcome,
    declare_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.llm.stream_projection import LoopEvent
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.interactions import answer_interaction
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.operation import CallReport, reporting_call
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._deployment_settings import set_public_base_url
from ..._fakes.addressing_channels import AddressingChannel
from ..._fakes.scripted_chat import answer
from ..._fakes.settling_channel import record_settles
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, subject_context, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_CANNOT_LAND = CallerAskLanding(can_land=False, label="chat")
_REFUSED = caller_ask_no_landing_outcome("chat")["message"]


class _NeutralChannel(AddressingChannel):
    """A channel that delivers each question it is handed at once."""

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        return self.outcome(delivery, ["m1"])


class _HeldChannel(AddressingChannel):
    """A channel whose delivery runs until it is stopped."""

    def __init__(self) -> None:
        self.delivering = asyncio.Event()

    async def deliver(self, delivery: ChannelDelivery) -> SendOutcome:
        self.delivering.set()
        await park_until(asyncio.Event())
        return self.outcome(delivery, [])


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _stored(platform: AskingPlatform, count: int) -> list[str]:
    """The questions stored, once there are ``count`` of them."""

    async def stored() -> bool:
        return len(await platform.questions()) >= count

    await poll_until(stored)
    return await platform.questions()


def _serve_caller_ask_after(platform: AskingPlatform, count: int) -> None:
    """Serve ``late_ask``, a tool that asks its caller once ``count`` questions are stored."""

    @platform.app.tools.tool(force=True, name="late_ask", meta={TOOL_META_PAUSES: True})
    async def late_ask() -> Any:
        """Ask the caller once the others asked."""
        await _stored(platform, count)
        return await platform.app.tools.run_tool("ask", ask_call(to="caller")["args"])


async def _assert_withdrawn(platform: AskingPlatform, interaction_id: str) -> None:
    """The question is out of every index and the answer door finds no interaction."""
    assert await platform.store.get_state(platform.redis, interaction_id) is None
    assert await platform.store.pending(platform.redis) == ([], [])
    assert platform.indexes_naming(interaction_id) == []
    with subject_context(), pytest.raises(NotFoundError, match="Interaction not found"):
        await answer_interaction(interaction_id, "late")


async def test_a_refused_caller_ask_withdraws_the_persons_question_of_its_step(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, register_channel: Callable[[str, Any], Any]
) -> None:
    set_public_base_url(monkeypatch, "https://host.example")
    settles = record_settles(monkeypatch)
    register_channel("neutral", _NeutralChannel())
    _serve_caller_ask_after(platform, 1)
    model = platform.stores.script(
        step(ask_call("c1", channel="neutral", recipient="r1"), tool_call("late_ask", "c2")), answer("never asked for")
    )

    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(ToolError) as raised:
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["as*", "late_ask"])

    assert str(raised.value) == _REFUSED
    assert len(model.sent) == 1
    [question] = await platform.questions()
    await _assert_withdrawn(platform, question)
    assert [(name, s.interaction_id, s.recipient, s.end) for name, s in settles] == [
        ("neutral", question, "r1", "withdrawn")
    ]


async def test_a_question_the_threads_store_would_not_outlive_is_withdrawn(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    horizon = datetime.now(UTC) + timedelta(hours=2)
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: horizon)
    served, outliving = horizon - timedelta(hours=1), horizon + timedelta(hours=1)
    platform.stores.script(step(ask_call("c1", expiry_at=served), ask_call("c2", expiry_at=outliving)))

    with pytest.raises(Exception, match="exceeds the run's retention horizon") as raised:
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    questions = await platform.questions()
    assert len(questions) == 2
    [named] = [question for question in questions if question in str(raised.value)]
    assert outliving.isoformat() in str(raised.value)
    assert horizon.isoformat() in str(raised.value)
    assert named in questions
    for question in questions:
        await _assert_withdrawn(platform, question)
    [(_provider, _saver)] = platform.stores.savers.items()
    assert platform.stores.redis is not None
    assert [key async for key in platform.stores.redis.scan_iter()] == []


async def test_a_call_stopped_after_it_stored_a_question_withdraws_it(platform: AskingPlatform) -> None:
    held = asyncio.Event()

    @platform.app.tools.tool(force=True, name="slow")
    async def slow() -> str:
        """Run until the call is stopped."""
        await _stored(platform, 1)
        held.set()
        await park_until(asyncio.Event())
        return "never"

    platform.stores.script(step(ask_call("c1"), tool_call("slow", "c2")))
    running = asyncio.create_task(
        platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", "slow"])
    )
    await wait_reached(held, "the held tool call")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    [question] = await platform.questions()
    await _assert_withdrawn(platform, question)


async def test_a_call_ended_by_its_event_sinks_error_withdraws_the_question_it_stored(platform: AskingPlatform) -> None:
    async def broken(event: LoopEvent) -> None:
        if event.name == "tool.result":
            raise RuntimeError("the sink broke")

    platform.stores.script(step(ask_call("c1")))
    report = CallReport(sink=broken)
    with reporting_call(report), pytest.raises(RuntimeError, match="the sink broke"):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    assert report.end is None
    [question] = await platform.questions()
    await _assert_withdrawn(platform, question)


async def test_a_call_stopped_while_its_question_is_delivered_withdraws_it(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, register_channel: Callable[[str, Any], Any]
) -> None:
    set_public_base_url(monkeypatch, "https://host.example")
    channel = _HeldChannel()
    register_channel("neutral", channel)
    platform.stores.script(step(ask_call("c1", channel="neutral", recipient="r1")))
    running = asyncio.create_task(
        platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    )
    await wait_reached(channel.delivering, "the question's delivery")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    [question] = await platform.questions()
    await _assert_withdrawn(platform, question)


async def test_a_resumed_run_that_ends_failed_withdraws_the_question_it_stored(platform: AskingPlatform) -> None:
    _serve_caller_ask_after(platform, 2)
    platform.stores.script(step(ask_call("c1")))
    with declare_caller_ask_landing(_CANNOT_LAND):
        paused = await platform.run(
            input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["as*", "late_ask"]
        )
    assert isinstance(paused, SuspendedInteraction)
    [first] = await platform.questions()
    platform.stores.script(step(ask_call("c2"), tool_call("late_ask", "c3")))

    await platform.answer(first, "blue")

    [_first, second] = await platform.questions()
    await _assert_withdrawn(platform, second)
    [(status, result)] = await platform.waiting_outcomes()
    assert (status, result["error"]) == ("failed", _REFUSED)


async def test_a_question_already_answered_stays_answered(platform: AskingPlatform) -> None:
    @platform.app.tools.tool(force=True, name="late_ask", meta={TOOL_META_PAUSES: True})
    async def late_ask() -> Any:
        """Ask the caller once a person's question was answered."""
        [question] = await _stored(platform, 1)
        with subject_context():
            await answer_interaction(question, "blue")
        return await platform.app.tools.run_tool("ask", ask_call(to="caller")["args"])

    platform.stores.script(step(ask_call("c1"), tool_call("late_ask", "c2")))
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(ToolError, match="cannot land on 'chat'"):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["as*", "late_ask"])

    [question] = await platform.questions()
    state = await platform.store.get_state(platform.redis, question)
    assert state is not None
    assert state.status == "answered"


async def test_a_nested_run_paused_in_the_same_step_keeps_its_own_pause(platform: AskingPlatform) -> None:
    await platform.saved_call("nested", tools=["as*"], thread="n", checkpoint_provider=DURABLE)
    nested_thread = thread_key(DURABLE, stored_thread_name("alice", "n"))

    @platform.app.tools.tool(force=True, name="late_ask", meta={TOOL_META_PAUSES: True})
    async def late_ask() -> Any:
        """Ask the caller once the nested run paused."""

        async def paused() -> bool:
            return bool(await pause_index().live_steps(nested_thread))

        await poll_until(paused)
        return await platform.app.tools.run_tool("ask", ask_call(to="caller")["args"])

    platform.stores.script(step(tool_call("nested", "c1", input={"text": "ask"}), tool_call("late_ask", "c2")))
    platform.stores.script(step(ask_call("n1")))
    with declare_caller_ask_landing(_CANNOT_LAND), pytest.raises(ToolError, match="cannot land on 'chat'"):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "late_ask"])

    [question] = await platform.questions()
    assert await platform.standing() == [question]
    platform.stores.script(answer("the nested run went on"))
    await platform.answer(question, "blue")
    assert platform.tool_lines("n") == ['{"answer": "blue", "reply_to": null, "params": null}']


async def test_a_call_that_pauses_withdraws_nothing(platform: AskingPlatform) -> None:
    platform.stores.script(step(ask_call("c1"), ask_call("c2")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    assert sorted(await platform.standing()) == sorted(paused.interaction_ids)
    assert len(paused.interaction_ids) == 2


async def test_an_answer_given_beside_an_ask_leaves_no_open_question(platform: AskingPlatform) -> None:
    schema = {
        "title": "Colour",
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    platform.stores.script(step(ask_call("c1"), tool_call("Colour", "c2", value="blue")))

    ended = await platform.run(
        input={"text": "go"},
        thread="t",
        checkpoint_provider=DURABLE,
        tools=["ask"],
        response_format=schema,
        llm_provider="anthropic",
    )

    assert ended == {"value": "blue"}
    [question] = await platform.questions()
    await _assert_withdrawn(platform, question)
