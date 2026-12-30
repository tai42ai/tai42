"""Two questions of one step answered at the same moment, one by a person and one by a resumer that waits: one answer
drives the step, the other leaves the run parked, and the run's end comes once."""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import pytest
from tai42_contract.interactions import (
    ParkedEntryGoneError,
    ResumeBuffered,
    RunParkedAnswer,
    RunResultAnswer,
    SuspendedInteraction,
)
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.interactions.visit import run_answer

from ._another_driver import a_run_of_another_driver, delivered_to, held_call_paused_on, read_by
from ._asking_platform import AskingPlatform, answer, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _paused_on_a_caller_and_a_person(platform: AskingPlatform, *tools: str) -> tuple[str, str]:
    """A call on thread ``t`` with ``tools``, paused on one step's two questions: its caller's, then a person's."""
    platform.stores.script(step(ask_call("c1", to="caller"), ask_call("c2", to="user")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask", *tools])
    assert isinstance(paused, SuspendedInteraction)
    [callers] = paused.caller_interaction_ids
    [persons] = [question for question in paused.interaction_ids if question != callers]
    return callers, persons


def _answers_read(platform: AskingPlatform) -> list[str]:
    """The answers that stand in the places of thread ``t``'s two questions."""
    return [json.loads(line)["answer"] for line in platform.tool_lines("t")[:2]]


def _once_written(
    monkeypatch: pytest.MonkeyPatch, redis: Any, interaction_id: str, act: Callable[[], Coroutine[Any, Any, None]]
) -> None:
    """Run ``act`` once, in this call's context, right after the command that writes ``interaction_id``'s answer."""
    execute, acted, context = redis.execute_command, False, contextvars.copy_context()

    async def _execute(*args: Any, **options: Any) -> Any:
        nonlocal acted
        reply = await execute(*args, **options)
        if f"output:{interaction_id}" in args and not acted:
            acted = True
            await asyncio.create_task(act(), context=context)
        return reply

    monkeypatch.setattr(redis, "execute_command", _execute)


async def test_a_waiting_resumer_whose_answer_is_written_first_is_told_the_run_is_parked(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    callers, persons = await _paused_on_a_caller_and_a_person(platform, "slow")
    platform.stores.script(step(tool_call("slow", "c3")), answer("both read"))
    answering: list[asyncio.Task[None]] = []

    async def _the_person_answers() -> None:
        answering.append(asyncio.create_task(platform.answer(persons, "round")))
        await wait_reached(held.running, "the drive the person's answer started")

    _once_written(monkeypatch, platform.stores.redis, callers, _the_person_answers)
    outcome = await platform.resume(callers, "blue")

    told = run_answer(outcome)
    assert isinstance(told, RunParkedAnswer)
    assert isinstance(told.suspended, ResumeBuffered)
    assert told.suspended.remaining_ids == []
    assert told.suspended.expiry_at is not None
    held.released.set()
    await asyncio.gather(*answering)
    assert await platform.waiting_outcomes() == [("finished", "both read")]
    assert _answers_read(platform) == ["blue", "round"]


async def test_a_waiting_resumer_is_told_the_run_is_parked_though_the_run_has_ended_meanwhile(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    callers, persons = await _paused_on_a_caller_and_a_person(platform)
    platform.stores.script(answer("both read"))

    async def _the_person_answers() -> None:
        await platform.answer(persons, "round")

    _once_written(monkeypatch, platform.stores.redis, callers, _the_person_answers)
    outcome = await platform.resume(callers, "blue")

    told = run_answer(outcome)
    assert isinstance(told, RunParkedAnswer)
    assert isinstance(told.suspended, ResumeBuffered)
    assert told.suspended.remaining_ids == []
    assert told.suspended.expiry_at is not None
    assert await platform.waiting_outcomes() == [("finished", "both read")]


async def test_a_second_answer_to_a_question_answered_already_is_refused_and_the_first_stands(
    platform: AskingPlatform,
) -> None:
    callers, persons = await _paused_on_a_caller_and_a_person(platform)
    await platform.resume(callers, "blue")

    with pytest.raises(ParkedEntryGoneError):
        await platform.resume(callers, "red")

    platform.stores.script(answer("both read"))
    await platform.answer(persons, "round")
    assert _answers_read(platform) == ["blue", "round"]


async def test_a_persons_answer_written_first_leaves_the_run_to_the_waiting_resumer(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    callers, persons = await _paused_on_a_caller_and_a_person(platform, "slow")
    platform.stores.script(step(tool_call("slow", "c3")), answer("both read"))
    resuming: list[asyncio.Task[Any]] = []

    async def _the_resumer_answers() -> None:
        resuming.append(asyncio.create_task(platform.resume(callers, "blue")))
        await wait_reached(held.running, "the drive the resumer's answer started")

    _once_written(monkeypatch, platform.stores.redis, persons, _the_resumer_answers)
    await platform.answer(persons, "round")

    assert not await platform.store.continuation_due_present(platform.redis, persons)
    held.released.set()
    [outcome] = await asyncio.gather(*resuming)
    assert run_answer(outcome) == RunResultAnswer(result="both read")
    assert await platform.waiting_outcomes() == []
    assert _answers_read(platform) == ["blue", "round"]


async def test_a_resumer_of_another_driver_whose_answer_is_written_first_is_fired_the_end_the_persons_answer_drove(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivered = delivered_to(platform)
    callers, persons = await held_call_paused_on(platform, "caller", "user", output_map="{wrapped: .}")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    async def _the_person_answers() -> None:
        await platform.answer(persons, "round")

    _once_written(monkeypatch, platform.stores.redis, callers, _the_person_answers)
    async with a_run_of_another_driver() as routing:
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()

    assert outcome.kind == "parked"
    assert delivered == [(routing.chain_key, "succeeded", {"wrapped": "nested done"})]
    assert read_by(holder) == ("success", '{"wrapped": "nested done"}')
    assert len(holder.sent) == 1
