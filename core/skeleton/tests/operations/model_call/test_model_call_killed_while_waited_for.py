"""A held call taken down, or its step alone aborted, beside the runs that wait for it: those of the run taken down go
with it, every other is told the call failed and ends at its own door."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.interactions import (
    PARK_COMPLETION_WITHDRAWN,
    ChainedResume,
    SuspendedInteraction,
    declare_caller_ask_landing,
)

from tai42_skeleton.interactions import reaper

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    DOOR_LANDS,
    LateParkingRun,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    driver_of,
    held_call_paused_on,
    questions_of,
    read_by,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _held_beside(
    platform: AskingPlatform, name: str = "other", *, parked: bool = True
) -> tuple[str, ChainedResume]:
    """A call on ``t`` started at the door ``holders``, holding a call on ``n`` that still asks a person, a run of the
    driver ``name`` at the door ``resumers`` waiting for it beside; the person's question and that run's routing."""
    with at_door("holders"):
        callers, persons = await held_call_paused_on(platform, "caller", "user")
    with at_door("resumers"):
        async with a_run_of_another_driver(name, parked=parked) as routing:
            await platform.resume(callers, "blue")
    return persons, routing


async def _kills_owed(platform: AskingPlatform, *ids: str) -> list[str]:
    return [each for each in ids if await platform.store.read_kill_due(platform.redis, each) is not None]


async def test_a_kill_takes_down_the_runs_own_holder_and_tells_a_run_of_another_door_the_call_failed(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    delivered = delivered_to(platform)
    persons, routing = await _held_beside(platform)

    await platform.cancel(persons)

    assert [(key, status) for key, status, _end in delivered] == [(routing.chain_key, "failed")]
    assert sorted(sent) == [
        ("holders", "withdrawn", {"tai42:run_killed": "cancelled"}),
        ("resumers", "succeeded", "other went on"),
    ]
    assert (await platform.live_steps("t"), await platform.live_steps("n")) == ([], [])
    assert await _kills_owed(platform, persons) == []


async def test_a_deliberate_take_down_is_withdrawn_at_its_own_door_and_a_failure_to_a_run_of_another(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    delivered = delivered_to(platform)
    persons, _routing = await _held_beside(platform)

    assert await tai42_app.interactions.kill_park(persons, reason="aborted", terminal=PARK_COMPLETION_WITHDRAWN)

    assert [status for _key, status, _end in delivered] == ["failed"]
    assert sorted((door, status) for door, status, _end in sent) == [
        ("holders", "withdrawn"),
        ("resumers", "succeeded"),
    ]


async def test_a_kill_reaches_a_run_parked_on_a_chained_call_alone_and_leaves_the_call_it_waited_for(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    persons, routing = await _held_beside(platform)
    door = await platform.store.read_waiter_door(platform.redis, routing.chain_key)
    assert door is not None

    assert await tai42_app.interactions.kill_run_if_pending(door.run_delivery_id, reason="taken down")

    assert driver_of("other").ended == [(routing.chain_key, "taken down")]
    assert sent == [("resumers", "failed", {"tai42:run_killed": "taken down"})]
    assert await _kills_owed(platform, routing.chain_key) == []
    assert not await tai42_app.interactions.kill_run_if_pending(door.run_delivery_id, reason="again")

    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))
    await platform.redeliver_due()
    delivered_to(platform)
    await platform.answer(persons, "round")
    assert sent[1:] == [("holders", "succeeded", "holder's own end")]


@pytest.mark.parametrize("aborted", [True, False], ids=["step-aborted", "run-killed"])
async def test_a_chained_call_names_the_step_or_the_run_parked_on_it(platform: AskingPlatform, aborted: bool) -> None:
    sent = sent_to_doors(platform)
    persons, routing = await _held_beside(platform)

    if aborted:
        assert await tai42_app.interactions.abort_parked_step(routing.chain_key, reason="taken down")
    else:
        assert await tai42_app.interactions.kill_park(routing.chain_key, reason="taken down")

    assert driver_of("other").ended == [(routing.chain_key, "taken down")]
    assert sent == ([] if aborted else [("resumers", "failed", {"tai42:run_killed": "taken down"})])
    assert await platform.store.question_pending(platform.redis, persons)
    assert await _kills_owed(platform, routing.chain_key) == []


async def test_an_aborted_step_tells_its_holder_and_every_other_and_ends_no_run(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform)
    persons, _routing = await _held_beside(platform)
    holder = platform.stores.script(answer("went on without it"))

    assert await tai42_app.interactions.abort_parked_step(persons, reason="aborted")

    status, _content = read_by(holder)
    assert status == "error"
    assert sorted(sent) == [
        ("holders", "succeeded", "went on without it"),
        ("resumers", "succeeded", "other went on"),
    ]
    assert not await platform.store.question_pending(platform.redis, persons)
    assert (await platform.live_steps("t"), await platform.live_steps("n")) == ([], [])
    assert await _kills_owed(platform, persons) == []
    assert not await tai42_app.interactions.abort_parked_step(persons, reason="again")


async def test_an_aborted_step_owes_a_run_that_has_not_parked_its_end_at_once(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    late = LateParkingRun(platform, "late")
    persons, routing = await _held_beside(platform, "late", parked=False)
    platform.stores.script(answer("went on without it"))

    assert await tai42_app.interactions.abort_parked_step(persons, reason="aborted")

    assert await _kills_owed(platform, persons) == [persons]
    assert late.told == []
    await late.park(routing.chain_key)
    await reaper.redeliver_due_kills_once()
    assert [status for status, _end in late.told] == ["failed"]
    assert ("holders", "succeeded", "went on without it") in sent
    assert await _kills_owed(platform, persons) == []


async def test_a_call_nobody_is_left_waiting_on_ends_with_its_question_and_nothing_of_it_is_delivered(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    with at_door("holders"):
        [persons] = await held_call_paused_on(platform, "user")
    key = (await platform.waiting_on(persons))[0].chain_key

    assert await tai42_app.interactions.abort_parked_step(key, reason="aborted")

    assert not await platform.store.question_pending(platform.redis, persons)
    assert (await platform.live_steps("t"), await platform.live_steps("n")) == ([], [])
    assert [[end.resolution for end in await platform.ends(thread)] for thread in ("t", "n")] == [
        ["aborted"],
        ["aborted"],
    ]
    assert (sent, await _kills_owed(platform, key, persons)) == ([], [])


async def test_a_call_another_run_waits_on_outlives_the_abort_of_its_holder_and_tells_that_run(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    delivered_to(platform)
    persons, _routing = await _held_beside(platform)
    key = (await platform.waiting_on(persons))[0].chain_key

    assert await tai42_app.interactions.abort_parked_step(key, reason="aborted")

    assert await platform.store.question_pending(platform.redis, persons)
    platform.stores.script(answer("nested done"))
    await platform.answer(persons, "round")
    assert sent == [("resumers", "succeeded", "other went on")]


async def test_the_abort_of_a_call_ends_the_calls_under_it_down_to_the_one_that_asks(platform: AskingPlatform) -> None:
    sent = sent_to_doors(platform)
    await platform.saved_call("low", tools=["ask"], thread="low", checkpoint_provider=DURABLE)
    await platform.saved_call("mid", tools=["low"], thread="mid", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("mid", input={"text": "go"})))
    platform.stores.script(step(tool_call("low", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    with at_door("holders"):
        paused = await platform.run(input={"text": "go"}, thread="top", checkpoint_provider=DURABLE, tools=["mid"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await questions_of(platform, "n1?")

    assert await tai42_app.interactions.abort_parked_step(paused.interaction_id, reason="aborted")

    assert not await platform.store.question_pending(platform.redis, question)
    assert [[end.resolution for end in await platform.ends(thread)] for thread in ("top", "mid", "low")] == [
        ["aborted"]
    ] * 3
    assert (sent, await _kills_owed(platform, question, *paused.interaction_ids)) == ([], [])


async def test_a_call_started_at_a_door_outlives_the_abort_of_the_run_that_answered_it_and_replies_there(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    platform.stores.script(step(ask_call("c1", to="caller"), ask_call("u1")))
    with at_door("starters"), declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    callers, persons = await questions_of(platform, "c1?", "u1?")
    with at_door("resumers"):
        async with a_run_of_another_driver() as routing:
            await platform.resume(callers, "blue")
    assert await platform.waiting_on(persons) == (routing,)

    assert await tai42_app.interactions.abort_parked_step(routing.chain_key, reason="aborted")

    assert await platform.store.question_pending(platform.redis, persons)
    assert await platform.waiting_on(persons) == ()
    platform.stores.script(answer("the call's own end"))
    await platform.answer(persons, "round")
    assert sent == [("starters", "succeeded", "the call's own end")]
