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
    RunTerminalFailed,
    SuspendedInteraction,
    declare_caller_ask_landing,
    declare_holder_caller_ask_landing,
    reset_chained_resume,
    reset_resume_continuation_tool,
    set_chained_resume,
    set_resume_continuation_tool,
)
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import PARK_SUPERSEDED_OUTCOME, new_chained_park_key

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


async def _held_call_paused_on_its_caller(platform: AskingPlatform) -> str:
    """A call on thread ``t``, on a door a caller ask lands on, holding a call paused on its caller's question."""
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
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
def _a_run_of_another_driver() -> Iterator[None]:
    """The bindings of a run of another driver around a call it chains; it takes no question of its."""
    routing = ChainedResume(delivery_tool="other_deliver", chain_key=new_chained_park_key(), asked_by=("other",))
    driver, chained = set_resume_continuation_tool("other_resume"), set_chained_resume(routing)
    try:
        with declare_holder_caller_ask_landing(_RESUMER_CANNOT_LAND):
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
