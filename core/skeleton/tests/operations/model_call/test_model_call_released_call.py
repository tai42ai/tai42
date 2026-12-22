"""A held call whose holder, a model call, went on without it: its end is its own run's and goes to the address its
question carries, and a run of another driver that answered it alone is fired it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import (
    PARK_COMPLETION_FAILED,
    PARK_COMPLETION_SUCCEEDED,
    ParkResumeUnauthorizedError,
    SuspendedInteraction,
)

from tai42_skeleton.operations.model_call.names import MODEL_CALL_CHAIN_DELIVERY_TOOL
from tai42_skeleton.operations.model_call.pause.chain import model_call_deliver_chained

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    a_run_of_another_driver,
    a_starter_left,
    delivered_to,
    questions_of,
    sent_to_doors,
    the_starter_ends,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._lost_drive import other_call_back
from ._rig import DURABLE
from ._state_bound import state_bound_door, updates_out_of_reach

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_STARTERS_END = ("starters", "succeeded", "starter's own end")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _released(platform: AskingPlatform, *, asks: str) -> str:
    """A call a model call released, paused on one question to ``asks``; the question."""
    return await a_starter_left(platform, asks=asks, released=True, delivery_tool=MODEL_CALL_CHAIN_DELIVERY_TOOL)


async def test_a_released_calls_end_goes_to_its_door_and_so_does_the_end_of_the_run_that_went_on(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    question = await _released(platform, asks="user")
    platform.stores.script(answer("nested done"))

    await platform.answer(question, "blue")

    assert sent == [("starters", "succeeded", "nested done")]
    await the_starter_ends(platform)
    assert sent == [("starters", "succeeded", "nested done"), _STARTERS_END]


async def test_a_released_calls_failure_goes_to_its_door_and_so_does_the_end_of_the_run_that_went_on(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    question = await _released(platform, asks="user")
    platform.stores.script(ConnectionError("the provider is out of reach"))

    await platform.answer(question, "blue")

    [(door, status, outcome)] = sent
    assert (door, status, outcome["error_type"]) == ("starters", "failed", "ProviderRefusalError")
    await the_starter_ends(platform)
    assert sent[1:] == [_STARTERS_END]


async def test_a_released_call_answered_by_another_run_tells_its_door_nothing_but_the_end_of_the_run_that_went_on(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform, "second")
    question = await _released(platform, asks="caller")
    platform.stores.script(answer("nested done"))
    async with a_run_of_another_driver("second"):
        outcome = await platform.resume(question, "blue")
    assert outcome.result == "nested done"

    await platform.redeliver_due()

    assert sent == []
    assert not await platform.store.continuation_due_present(platform.redis, question)
    await the_starter_ends(platform)
    assert sent == [_STARTERS_END]


async def test_a_run_that_failed_beside_a_call_it_had_started_writes_no_state_from_that_calls_end(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, updated_from = sent_to_doors(platform), updates_out_of_reach(monkeypatch, 0)

    @platform.app.tools.tool(force=True)
    async def breaks_the_run() -> SuspendedInteraction:
        """Return a pause it does not declare, once the call beside it has paused."""
        await other_call_back(platform)
        return SuspendedInteraction(interaction_id="undeclared", expiry_at=datetime.now(UTC) + timedelta(days=1))

    on = {"checkpoint_provider": DURABLE}
    await platform.saved_call("left", tools=["ask"], thread="n", **on)
    await platform.saved_call("starts", tools=["ask", "left", "breaks_the_run"], thread="t", **on)
    platform.stores.script(step(ask_call("s1")))
    with state_bound_door("starters"):
        await platform.run("starts", input={"text": "go"})
    [question] = await questions_of(platform, "s1?")
    platform.stores.script(step(tool_call("left", "c1", input={"text": "ask"}), tool_call("breaks_the_run", "c2")))
    platform.stores.script(step(ask_call("l1")))
    await platform.answer(question, "yes")
    [(door, status, outcome)] = sent
    assert (door, status, outcome["error_type"]) == ("starters", "failed", "UndeclaredPauseError")

    [left] = await questions_of(platform, "l1?")
    platform.stores.script(answer("left's own end"))
    await platform.answer(left, "yes")

    assert sent[1:] == [("starters", "succeeded", "left's own end")]
    assert updated_from == []


@pytest.mark.parametrize("status", [PARK_COMPLETION_SUCCEEDED, PARK_COMPLETION_FAILED])
async def test_a_delivery_the_platform_did_not_admit_is_refused_whatever_its_status(
    platform: AskingPlatform, status: str
) -> None:
    with pytest.raises(ParkResumeUnauthorizedError):
        await model_call_deliver_chained("tai42:chained-park:unknown", status, {"status": "error"})
