"""An end the run that waited for it inline never read, its worker lost: the platform's next delivery fires it to that
run as to every other that waits for it, and the run that answers again reads it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import (
    RunEnd,
    RunFailed,
    declare_caller_ask_landing,
    reset_drive_redelivery,
    set_drive_redelivery,
)
from tai42_contract.presets import preset_output_failed_outcome
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    DOOR_LANDS,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    held_call_paused_on,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool
from ._worker_death import WorkerDiedError, dies_once_written

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

_HOLDERS_END = ("holders", "succeeded", "holder done")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


@pytest.fixture
def slow(platform: AskingPlatform) -> HeldTool:
    """The tool ``slow``, which the held call reaches."""
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    return held


async def _held_call(platform: AskingPlatform) -> tuple[str, str]:
    """A call started at the door ``holders``, holding one paused on two callers' questions; the questions."""
    with at_door("holders"):
        one, two = await held_call_paused_on(platform, "caller", "caller", tools=("ask", "slow"))
    return one, two


async def _dies_at_the_end_of(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the worker die once the end of the paused call on thread ``n`` is recorded."""
    [paused] = await platform.live_steps("n")
    end_key = pause_index().resolution_key(thread_key(DURABLE, stored_thread_name("alice", "n")), paused)
    dies_once_written(monkeypatch, platform.stores.redis, lambda args: args[0] == "EVAL" and end_key in args)


async def _worker_dies_once_the_end_is_recorded(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, _slow: HeldTool, question: str
) -> None:
    """Give the last answer, which ends the held call; the worker dies before the resumer reads the end."""
    await _dies_at_the_end_of(platform, monkeypatch)
    platform.stores.script(answer("nested done"))
    with pytest.raises(WorkerDiedError):
        await platform.resume(question, "green")


async def _resumer_is_cancelled(
    platform: AskingPlatform, _monkeypatch: pytest.MonkeyPatch, slow: HeldTool, question: str
) -> None:
    """Give the last answer, and cancel the resumer while a tool of the held call runs."""
    platform.stores.script(step(tool_call("slow", "n3")))
    resuming = asyncio.create_task(platform.resume(question, "green"))
    await wait_reached(slow.running, "the held call's tool call")
    resuming.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resuming


@pytest.mark.parametrize("lost", [_worker_dies_once_the_end_is_recorded, _resumer_is_cancelled])
@pytest.mark.parametrize("given_up", [False, True], ids=["redelivered", "given-up"])
async def test_an_end_whose_resumer_was_lost_reaches_the_holder_and_the_resumers_own_run(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, slow: HeldTool, lost: Any, given_up: bool
) -> None:
    sent, delivered = sent_to_doors(platform), delivered_to(platform)
    one, two = await _held_call(platform)
    async with a_run_of_another_driver() as routing:
        await platform.resume(one, "blue")
        await lost(platform, monkeypatch, slow, two)
    platform.stores.script(answer("holder done"))

    if given_up:
        await platform.let_resume_lapse(two)
        await reaper.redeliver_due_continuations_once()
    else:
        await platform.redeliver_resume(two)

    [nested_end] = await platform.ends("n")
    assert sent == [_HOLDERS_END]
    assert [(key, status) for key, status, _end in delivered] == [
        (routing.chain_key, "failed" if isinstance(nested_end.value, RunFailed) else "succeeded")
    ]
    assert not await platform.store.continuation_due_present(platform.redis, two)


async def test_a_resumer_that_answers_again_after_its_worker_died_reads_the_end(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, slow: HeldTool
) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform)
    one, two = await _held_call(platform)
    async with a_run_of_another_driver():
        await platform.resume(one, "blue")
        await _worker_dies_once_the_end_is_recorded(platform, monkeypatch, slow, two)
        platform.stores.script(answer("holder done"))
        await platform.redeliver_resume(two)

        receiving = set_drive_redelivery(False)
        try:
            end = await resume_model_call(two, "green")
        finally:
            reset_drive_redelivery(receiving)

    assert end == RunEnd(run_delivery_id=None, result="nested done")
    assert sent == [_HOLDERS_END]


async def test_a_failed_end_whose_resumer_was_lost_once_its_answer_was_refused_reaches_the_calls_door(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    refuses = 'if .answer == "red" then error("no red") else . end'
    await platform.app.preset_manager.register("picky", "ask", {}, [], "Ask.", output_map=refuses)
    await platform.saved_call("own", tools=["picky"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step({**ask_call("n1", to="caller"), "name": "picky"}))
    with at_door("own"), declare_caller_ask_landing(DOOR_LANDS):
        await platform.run("own", input={"text": "go"})
    [question] = await platform.questions()
    await _dies_at_the_end_of(platform, monkeypatch)

    async with a_run_of_another_driver():
        with pytest.raises(WorkerDiedError):
            await platform.resume(question, "red")
    await platform.redeliver_resume(question)

    assert sent == [("own", "failed", preset_output_failed_outcome("picky", "preset 'picky' output map failed"))]
    assert await platform.live_steps("n") == []
    assert not await platform.store.continuation_due_present(platform.redis, question)
