"""A held model call resumed by a run of another driver, which chains it under its own routing and waits for it: the
call's end is the resumer's, and the run that held the call before is told it was taken over."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import (
    CallerAskLanding,
    ChainedResume,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    reset_chained_resume,
    reset_resume_continuation_tool,
    set_chained_resume,
    set_resume_continuation_tool,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import PARK_SUPERSEDED_OUTCOME, new_chained_park_key

from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.persist import chain_from_entry

from ..._fakes.scripted_chat import ScriptedChatModel, answer
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_DOOR_LANDS = CallerAskLanding(can_land=True, label="chat")
_RESUMER_CANNOT_LAND = CallerAskLanding(can_land=False, label="resumer")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _held_call_paused_on_its_caller(platform: AskingPlatform, output_map: str | None = None) -> str:
    """A call on thread ``t``, on a door a caller ask lands on, holding a call paused on its caller's question.

    The call held is a saved one, its result reshaped by ``output_map`` where one is given.
    """
    fixed = {"tools": ["ask"], "thread": "n", "checkpoint_provider": DURABLE}
    await platform.app.preset_manager.register("nested", "model_call", fixed, [], "A call.", output_map=output_map)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(_DOOR_LANDS):
        paused = await platform.run(
            input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"]
        )
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    return question


@contextlib.contextmanager
def _a_run_of_another_driver(name: str = "other", landing: CallerAskLanding = _RESUMER_CANNOT_LAND) -> Iterator[None]:
    """The bindings of a run of the driver ``name`` around a call it chains, declaring ``landing``."""
    routing = ChainedResume(delivery_tool=f"{name}_deliver", chain_key=new_chained_park_key(), asked_by=(name,))
    driver, chained = set_resume_continuation_tool(f"{name}_resume"), set_chained_resume(routing)
    try:
        with declare_holder_caller_ask_landing(landing):
            yield
    finally:
        reset_chained_resume(chained)
        reset_resume_continuation_tool(driver)


def _read_by(model: ScriptedChatModel) -> tuple[str, Any]:
    """The status and the content of the one tool result the model's first request was sent."""
    [line] = [message for message in model.sent[0] if isinstance(message, ToolMessage)]
    return line.status, line.content


async def test_the_resumer_is_handed_the_calls_end_and_the_holder_reads_that_it_was_taken_over(
    platform: AskingPlatform,
) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on without it"))

    with _a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert _read_by(holder) == ("error", failed_outcome_text(PARK_SUPERSEDED_OUTCOME))


async def test_the_resumer_is_handed_the_calls_end_as_the_calls_output_map_shapes_it(platform: AskingPlatform) -> None:
    question = await _held_call_paused_on_its_caller(platform, "{wrapped: .}")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on without it"))

    with _a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", {"wrapped": "nested done"})


async def test_a_resumer_bound_to_the_chain_that_holds_the_call_takes_nothing_over(platform: AskingPlatform) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    entry = await pause_index().read_entry(question)
    assert entry is not None
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    with _a_run_of_another_driver():
        held_by = set_chained_resume(chain_from_entry(entry))
        try:
            outcome = await platform.resume(question, "blue")
        finally:
            reset_chained_resume(held_by)

    assert (outcome.kind, outcome.result) == ("result", "went on with it")
    assert _read_by(holder) == ("success", "nested done")


async def test_the_holder_told_goes_on_under_its_doors_declaration_and_not_the_resumers(
    platform: AskingPlatform,
) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(ask_call("c2", to="caller")))

    with _a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    [_first, second] = await platform.questions()
    assert await platform.standing() == [second]
    state = await platform.store.get_state(platform.redis, second)
    assert state is not None
    assert state.request.caller_ask_landing == _DOOR_LANDS


async def test_the_failed_end_of_a_call_taken_over_is_raised_to_the_resumer(platform: AskingPlatform) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    platform.stores.script(ConnectionError("the provider is out of reach"))
    holder = platform.stores.script(answer("went on without it"))

    with _a_run_of_another_driver(), pytest.raises(RunTerminalFailed) as raised:
        await platform.resume(question, "blue")

    assert raised.value.outcome["error_type"] == "ProviderRefusalError"
    assert _read_by(holder) == ("error", failed_outcome_text(PARK_SUPERSEDED_OUTCOME))


async def test_a_holder_that_ends_failed_once_told_leaves_the_resumer_the_calls_own_end(
    platform: AskingPlatform,
) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    platform.stores.script(answer("nested done"))
    platform.stores.script(ConnectionError("the holder's provider is out of reach"))

    with _a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert await platform.live_steps("n") == []
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value, nested_end.chain) == ("terminal", "nested done", None)
    [holders_end] = await platform.ends("t")
    assert (holders_end.resolution, holders_end.chain) == ("terminal", None)
    assert isinstance(holders_end.value, RunFailed)
    assert holders_end.value.outcome["error_type"] == "ProviderRefusalError"


async def test_a_notice_to_the_superseded_holder_that_raises_is_raised_to_the_resumer_after_the_calls_end_is_recorded(
    monkeypatch: pytest.MonkeyPatch, platform: AskingPlatform
) -> None:
    question = await _held_call_paused_on_its_caller(platform)
    platform.stores.script(answer("nested done"))
    run_tool = platform.app.tools.run_tool

    async def _notice_fails(tool: str, *arguments: Any, **named: Any) -> Any:
        if tool == MODEL_CALL_CHAIN_DELIVERY_TOOL:
            raise ConnectionError("the holder's worker is out of reach")
        return await run_tool(tool, *arguments, **named)

    monkeypatch.setattr(platform.app.tools, "run_tool", _notice_fails)
    with _a_run_of_another_driver(), pytest.raises(ConnectionError, match="the holder's worker is out of reach"):
        await platform.resume(question, "blue")

    assert await platform.live_steps("n") == []
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value) == ("terminal", "nested done")


async def test_a_superseded_holder_of_another_driver_whose_delivery_tool_raises_its_failed_end_leaves_the_resumer_the_calls_own_end(  # noqa: E501
    platform: AskingPlatform,
) -> None:
    told: list[tuple[str, Any]] = []

    @platform.app.tools.tool(force=True, name="holder_deliver", meta={TOOL_META_PAUSES: True})
    async def holder_deliver(chain_token: str, status: str, result: dict[str, Any]) -> Any:
        """Go on with the held call's end, and fail."""
        told.append((status, result))
        raise RunTerminalFailed({"holder": "failed"})

    platform.stores.script(step(ask_call("n1", to="caller")))
    with _a_run_of_another_driver("holder", _DOOR_LANDS):
        paused = await platform.run(input={"text": "go"}, thread="n", checkpoint_provider=DURABLE, tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("nested done"))

    with _a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert told == [("failed", PARK_SUPERSEDED_OUTCOME)]
    assert await platform.live_steps("n") == []
