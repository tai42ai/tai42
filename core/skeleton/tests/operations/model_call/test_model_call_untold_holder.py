"""A give-up on a model call's question whose answer, or whose end, is owed to a run that can never be told.

It fails no other run: a holder that is part of what the question's door started is failed under its own chain key,
so that the end of a run at that door that went on without the holder still arrives; any other's failure goes to that
run's own door.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import (
    SuspendedInteraction,
    declare_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.park_index import DriveInProgressError
from tai42_kit.interactions.park_wait import WaiterNotParkedError

from tai42_skeleton.interactions import reaper
from tai42_skeleton.interactions.store import InteractionStore

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    DOOR_LANDS,
    LateParkingRun,
    a_run_of_another_driver,
    a_starter_left,
    at_door,
    delivered_to,
    driver_of,
    held_call_paused_on,
    holder_out_of_reach,
    questions_of,
    sent_to_doors,
    the_starter_ends,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_FAILED = ("starters", "failed", {"tai42:resume_abandoned": True})
_STARTERS_END = ("starters", "succeeded", "starter's own end")


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _far() -> datetime:
    """A deadline a lapse of an owed resume does not reach."""
    return datetime.now(UTC) + timedelta(days=5)


async def _owed(platform: AskingPlatform, question: str) -> bool:
    return await platform.store.continuation_due_present(platform.redis, question)


async def _given_up_at_the_bound(platform: AskingPlatform, question: str) -> None:
    await platform.let_resume_reach_its_bound(question)
    await reaper.redeliver_due_continuations_once()


_RELEASED = pytest.mark.parametrize("released", [True, False], ids=["released", "waited-for"])


@_RELEASED
async def test_a_holder_a_run_at_the_door_started_fails_under_its_own_name_beside_a_resumer(
    platform: AskingPlatform, released: bool
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "holder")
    delivered = delivered_to(platform, "second")
    question = await a_starter_left(platform, asks="caller", released=released)
    platform.stores.script(answer("nested done"))
    async with a_run_of_another_driver("second") as second:
        await platform.resume(question, "blue")

    await _given_up_at_the_bound(platform, question)
    assert sent == [_FAILED]
    assert delivered == [(second.chain_key, "succeeded", "nested done")]
    assert not await _owed(platform, question)

    if released:
        await the_starter_ends(platform)
        assert sent == [_FAILED, _STARTERS_END]


@_RELEASED
async def test_an_end_owed_to_a_holder_a_run_at_the_door_started_fails_it_under_its_own_name(
    platform: AskingPlatform, released: bool
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "holder")
    question = await a_starter_left(platform, asks="user", released=released)
    platform.stores.script(answer("nested done"))
    with pytest.raises(WaiterNotParkedError):
        await platform.answer(question, "blue")

    await _given_up_at_the_bound(platform, question)
    assert sent == [_FAILED]
    assert not await _owed(platform, question)

    if released:
        await the_starter_ends(platform)
        assert sent == [_FAILED, _STARTERS_END]


async def test_a_give_up_at_the_bound_whose_clear_fails_fails_the_holder_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "holder")
    question = await a_starter_left(platform, asks="user", released=True)
    platform.stores.script(answer("nested done"))
    with pytest.raises(WaiterNotParkedError):
        await platform.answer(question, "blue")

    async def _unreachable(*_arguments: Any) -> None:
        raise ConnectionError("the store is out of reach")

    with monkeypatch.context() as patched:
        patched.setattr(InteractionStore, "clear_continuation_due", _unreachable)
        await _given_up_at_the_bound(platform, question)
    assert sent == [_FAILED]
    assert await _owed(platform, question)

    await _given_up_at_the_bound(platform, question)
    assert sent == [_FAILED]
    assert not await _owed(platform, question)

    await the_starter_ends(platform)
    assert sent == [_FAILED, _STARTERS_END]


async def test_a_give_up_on_an_end_whose_holder_is_being_driven_leaves_it_owed_until_later(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)

    async def holder_deliver(chain_token: str, status: str, result: Any = None) -> Any:
        """Refuse the end while another worker drives the holder."""
        raise DriveInProgressError("holder", "step")

    platform.app.tools.tool(force=True, name="holder_deliver", meta={TOOL_META_PAUSES: True})(holder_deliver)
    question = await a_starter_left(platform, asks="user", released=True)
    [holding] = await platform.waiting_on(question)
    await driver_of("holder").park(holding.chain_key)
    platform.stores.script(answer("nested done"))
    await platform.answer(question, "blue")
    due = platform.store.continuation_due_key(question)
    await platform.let_resume_lapse(question)
    lapsed = int(await platform.redis.hget(due, "deadline_ms"))

    await reaper.redeliver_due_continuations_once()

    assert sent == []
    assert int(await platform.redis.hget(due, "deadline_ms")) > lapsed


async def test_a_holder_of_a_call_started_at_a_door_leaves_that_door_the_calls_own_end(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "first")
    delivered_to(platform, "second")
    await platform.saved_call("own", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(ask_call("n1", to="caller"), ask_call("n2")))
    with at_door("own"), declare_caller_ask_landing(DOOR_LANDS):
        assert isinstance(await platform.run("own", input={"text": "go"}), SuspendedInteraction)
    callers, persons = await questions_of(platform, "n1?", "n2?")
    async with a_run_of_another_driver("first", DOOR_LANDS, parked=False) as first:
        await platform.resume(callers, "blue")
    platform.stores.script(step(ask_call("n3", to="caller", expiry_at=_far()), ask_call("n4", expiry_at=_far())))
    await platform.answer(persons, "round")
    again, last = await questions_of(platform, "n3?", "n4?")
    async with a_run_of_another_driver("second"):
        await platform.resume(again, "green")
    platform.stores.script(answer("own done"))
    with pytest.raises(WaiterNotParkedError, match=first.chain_key):
        await platform.answer(last, "yes")

    await _given_up_at_the_bound(platform, last)

    outcomes = sorted(await platform.waiting_outcomes(), key=lambda outcome: outcome[0])
    assert outcomes == [("failed", _FAILED[2]), ("finished", "second went on")]
    assert not await _owed(platform, last)
    assert sent == [("own", "succeeded", "own done")]


async def test_an_end_owed_to_a_run_that_never_parked_is_given_up_and_the_holder_tells_its_door_its_own_end(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "first")
    with at_door("holders"):
        callers, persons = await held_call_paused_on(platform, "caller", "user")
    async with a_run_of_another_driver("first", parked=False) as first:
        await platform.resume(callers, "blue")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))
    with pytest.raises(WaiterNotParkedError, match=first.chain_key):
        await platform.answer(persons, "round")

    await _given_up_at_the_bound(platform, persons)

    assert sent == [("holders", "succeeded", "holder's own end")]
    assert await platform.waiting_outcomes() == [("failed", _FAILED[2])]
    assert not await _owed(platform, persons)


async def test_a_run_that_answered_a_call_fails_at_its_own_door_where_the_call_asked_again_under_it(
    platform: AskingPlatform,
) -> None:
    sent = sent_to_doors(platform)
    LateParkingRun(platform, "first")
    with at_door("holders"):
        [callers] = await held_call_paused_on(platform, "caller")
    platform.stores.script(step(ask_call("n2")))
    with at_door("firsts"):
        async with a_run_of_another_driver("first", parked=False) as first:
            await platform.resume(callers, "blue")
    [persons] = await questions_of(platform, "n2?")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder's own end"))
    with pytest.raises(WaiterNotParkedError, match=first.chain_key):
        await platform.answer(persons, "round")

    await _given_up_at_the_bound(platform, persons)

    assert sent == [
        ("holders", "succeeded", "holder's own end"),
        ("firsts", "failed", {"tai42:resume_abandoned": True}),
    ]
    assert not await _owed(platform, persons)


async def test_a_holder_whose_call_asked_again_still_fails_at_its_door(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    with at_door("holders"):
        [persons] = await held_call_paused_on(platform, "user")
    platform.stores.script(step(ask_call("n2")))
    await platform.answer(persons, "blue")
    [again] = await questions_of(platform, "n2?")
    holder_out_of_reach(platform, monkeypatch)
    platform.stores.script(answer("nested done"))
    with pytest.raises(ConnectionError, match="the holder is out of reach"):
        await platform.answer(again, "round")

    await _given_up_at_the_bound(platform, again)

    assert sent == [("holders", "failed", {"tai42:resume_abandoned": True})]
    assert not await _owed(platform, again)
