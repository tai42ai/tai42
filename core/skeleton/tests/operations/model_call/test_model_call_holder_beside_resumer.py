"""The run that holds a call, beside a run of another driver that answered the call's question: each waits for the
call's end and is fired it, the holder going on as the run it is, at its own door, whatever becomes of the resumer."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction, declare_caller_ask_landing

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    DOOR_LANDS,
    LateParkingRun,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    held_call_paused_on,
    questions_of,
    read_by,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE
from ._worker_death import WorkerDiedError, dies_once_written

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _owed(platform: AskingPlatform, question: str) -> bool:
    """Whether the platform still owes ``question``'s answer a delivery."""
    return await platform.store.continuation_due_present(platform.redis, question)


@pytest.mark.parametrize("asks_a_person", [False, True], ids=["ends-at-once", "asks-a-person"])
async def test_the_end_of_the_holder_goes_to_the_door_it_started_at(
    platform: AskingPlatform, asks_a_person: bool
) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform)
    with at_door("holders"):
        [callers] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    if asks_a_person:
        platform.stores.script(step(ask_call("c3")))
    holder = platform.stores.script(answer("went on with it"))

    with at_door("resumers"):
        async with a_run_of_another_driver():
            await platform.resume(callers, "blue")
    await platform.redeliver_due()
    if asks_a_person:
        [persons] = await questions_of(platform, "c3?")
        await platform.answer(persons, "yes")

    assert sent == [("holders", "succeeded", "went on with it")]
    assert len(holder.sent) == 1
    assert await platform.live_steps("t") == []
    assert not await _owed(platform, callers)


async def test_a_resumer_that_has_not_parked_yet_fails_no_other_and_is_fired_the_end_at_once_where_it_has(
    platform: AskingPlatform,
) -> None:
    first, second = LateParkingRun(platform, "first"), delivered_to(platform, "second")
    one, two = await held_call_paused_on(platform, "caller", "caller")
    async with a_run_of_another_driver("first", parked=False) as routing:
        await platform.resume(one, "blue")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    async with a_run_of_another_driver("second") as last:
        outcome = await platform.resume(two, "green")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert read_by(holder) == ("success", "nested done")
    assert await _owed(platform, two)
    assert first.told == []
    await first.park(routing.chain_key)
    await platform.redeliver_due()
    assert first.told == [("succeeded", "nested done")]
    assert second == [(last.chain_key, "succeeded", "nested done")]
    assert read_by(holder) == ("success", "nested done")
    assert len(holder.sent) == 1
    assert not await _owed(platform, two)


async def test_a_resumer_that_never_parks_is_failed_at_the_bound_and_its_failure_waits_on_its_own_subject(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    first = LateParkingRun(platform, "first")
    second = delivered_to(platform, "second")
    with at_door("holders"):
        one, two = await held_call_paused_on(platform, "caller", "caller")
    async with a_run_of_another_driver("first", parked=False):
        await platform.resume(one, "blue")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on with it"))
    async with a_run_of_another_driver("second") as last:
        await platform.resume(two, "green")

    await platform.let_resume_reach_its_bound(two)
    await reaper.redeliver_due_continuations_once()

    assert sent == [("holders", "succeeded", "went on with it")]
    assert second == [(last.chain_key, "succeeded", "nested done")]
    assert first.told == []
    outcomes = sorted(await platform.waiting_outcomes(), key=lambda outcome: outcome[0])
    assert outcomes == [("failed", {"tai42:resume_abandoned": True}), ("finished", "second went on")]
    assert not await _owed(platform, two)


async def test_the_holder_is_fired_the_end_where_the_resumers_worker_dies_once_its_answer_is_written(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivered = delivered_to(platform)
    callers, persons = await held_call_paused_on(platform, "caller", "user")
    dies_once_written(monkeypatch, platform.stores.redis, lambda args: f"output:{callers}" in args)

    async with a_run_of_another_driver() as routing:
        with pytest.raises(WorkerDiedError):
            await platform.resume(callers, "blue")
    await platform.redeliver_resume(callers)

    assert not await _owed(platform, callers)
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    await platform.answer(persons, "round")
    assert delivered == [(routing.chain_key, "succeeded", "nested done")]
    assert read_by(holder) == ("success", "nested done")


async def test_the_holder_and_the_resumer_are_fired_the_end_where_the_resumers_worker_dies_once_it_is_recorded(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, delivered = sent_to_doors(platform), delivered_to(platform)
    with at_door("holders"):
        [callers] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    index = pause_index()
    nested = thread_key(DURABLE, stored_thread_name("alice", "n"))
    [paused] = await platform.live_steps("n")
    end_key = index.resolution_key(nested, paused)
    dies_once_written(monkeypatch, platform.stores.redis, lambda args: args[0] == "EVAL" and end_key in args)

    async with a_run_of_another_driver() as routing:
        with pytest.raises(WorkerDiedError):
            await platform.resume(callers, "blue")
    await platform.redeliver_resume(callers)

    assert read_by(holder) == ("success", "nested done")
    assert delivered == [(routing.chain_key, "succeeded", "nested done")]
    assert sent == [("holders", "succeeded", "went on with it")]
    assert not await _owed(platform, callers)


async def test_each_run_reads_an_end_shaped_by_its_own_output_map_alone(platform: AskingPlatform) -> None:
    for name, tools, thread, output_map in (
        ("nested", ["ask"], "n", "{of_nested: .}"),
        ("holding", ["nested"], "t", "{of_holding: .}"),
    ):
        fixed = {"tools": tools, "thread": thread, "checkpoint_provider": DURABLE}
        await platform.app.preset_manager.register(name, "model_call", fixed, [], "A call.", output_map=output_map)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(DOOR_LANDS):
        assert isinstance(await platform.run("holding", input={"text": "go"}), SuspendedInteraction)
    [callers] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on with it"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()

    assert outcome.result == {"of_nested": "nested done"}
    assert await platform.waiting_outcomes() == [("finished", {"of_holding": "went on with it"})]
