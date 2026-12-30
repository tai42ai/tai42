"""A model call started by a run that holds a state binding, where the call pauses on a person's question.

The holder's updates read the call's end only where the holder waits on it: a holder that ends on its own keeps its own
write, a failed one makes none, and the call is resumed and ends as any other.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.tools import TOOL_META_PAUSES

from ..._fakes.scripted_chat import answer
from ..._fakes.states_facet_writes import RecordingStatesFacet
from ...interactions._recorded_states_platform import writes_its_result, written
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


@pytest.fixture
def states(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> RecordingStatesFacet:
    """The platform's states facet, recording the writes it is asked to make."""
    facet = RecordingStatesFacet(record={})
    facet.patch_onto(platform.app._states_facet, monkeypatch)
    return facet


async def _serve_holder(platform: AskingPlatform, then: Literal["ends", "fails", "waits"]) -> None:
    """Register ``holder``, a bound run that starts a model call and goes on as ``then`` says."""

    @platform.app.tools.tool(force=True, name="starts_a_call", meta={TOOL_META_PAUSES: True})
    async def starts_a_call() -> Any:
        """Start a model call."""
        paused = await platform.app.tools.run_tool(
            "model_call", {"input": {"text": "go"}, "thread": "t", "checkpoint_provider": DURABLE, "tools": ["ask"]}
        )
        assert isinstance(paused, SuspendedInteraction)
        if then == "fails":
            raise ValueError("the holder broke")
        return paused if then == "waits" else "the holder's end"

    await platform.app.preset_manager.register(
        "holder", "starts_a_call", {}, [], "A holder.", state_binding=writes_its_result(), version=1
    )


async def test_a_holder_that_ended_well_keeps_its_own_write(
    platform: AskingPlatform, states: RecordingStatesFacet
) -> None:
    await _serve_holder(platform, "ends")
    platform.stores.script(step(ask_call("c1")))
    resumed = platform.stores.script(answer("the call's end"))

    assert await platform.run("holder") == "the holder's end"
    [question] = await platform.questions()
    await platform.answer(question, "yes")

    assert len(resumed.sent) == 1
    assert states.applies == written("the holder's end")


async def test_a_failed_holder_writes_nothing(platform: AskingPlatform, states: RecordingStatesFacet) -> None:
    await _serve_holder(platform, "fails")
    platform.stores.script(step(ask_call("c1")))
    resumed = platform.stores.script(answer("the call's end"))

    with pytest.raises(ValueError, match=r"^the holder broke$"):
        await platform.run("holder")
    [question] = await platform.questions()
    await platform.answer(question, "yes")

    assert len(resumed.sent) == 1
    assert states.applies == []


async def test_a_holder_that_waits_on_the_call_writes_the_calls_end(
    platform: AskingPlatform, states: RecordingStatesFacet
) -> None:
    await _serve_holder(platform, "waits")
    platform.stores.script(step(ask_call("c1")))
    platform.stores.script(answer("the call's end"))

    assert isinstance(await platform.run("holder"), SuspendedInteraction)
    assert states.applies == []
    [question] = await platform.questions()
    await platform.answer(question, "yes")

    [(_program, [write])] = states.applies
    assert "the call's end" in str(write["value"])
