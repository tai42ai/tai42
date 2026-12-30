"""What an answer to a held call's question owes a run that holds the call is delivered until the answer's deadline: a
delivery that raises is tried again, and only the give-up at the deadline, its own try failed, ends it."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction
from tai42_contract.presets import preset_output_failed_outcome
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_wait import WaiterNotParkedError

from tai42_skeleton.interactions import reaper
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import persist
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    LateParkingRun,
    a_run_of_another_driver,
    at_door,
    held_call_paused_on_an_ask_that_refuses_red,
    holder_out_of_reach,
    read_by,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

_ABANDONED = {"tai42:resume_abandoned": True}
_REFUSED = preset_output_failed_outcome("picky", "preset 'picky' output map failed")

_doors = pytest.mark.parametrize("door", [True, False], ids=["at-a-door", "no-door"])


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _owed(platform: AskingPlatform, question: str) -> bool:
    return await platform.store.continuation_due_present(platform.redis, question)


async def _given_up_at_the_bound(platform: AskingPlatform, question: str) -> None:
    """Let ``question``'s owed resume pass its deadline, then its bound, the platform giving it up at each."""
    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()
    assert await _owed(platform, question)
    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()


async def _refused_twice_out_of_reach(platform: AskingPlatform, *, door: bool) -> str:
    """A held call's question, the person's answer to it refused and the failed end's first two deliveries raised."""
    with at_door("holders") if door else contextlib.nullcontext():
        [question] = await held_call_paused_on_an_ask_that_refuses_red(platform, "user")
    with pytest.raises(ConnectionError, match="the holder is out of reach"):
        await platform.answer(question, "red")
    assert await _owed(platform, question)
    with pytest.raises(ConnectionError, match="the holder is out of reach"):
        await platform.redeliver_resume(question)
    assert await _owed(platform, question)
    assert await platform.live_steps("n") == []
    return question


@_doors
async def test_a_refused_answers_end_reaches_a_holder_out_of_reach_once_it_is_back(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, door: bool
) -> None:
    sent = sent_to_doors(platform)
    holder_out_of_reach(platform, monkeypatch, times=2)
    question = await _refused_twice_out_of_reach(platform, door=door)
    holder = platform.stores.script(answer("holder went on"))

    await platform.redeliver_resume(question)

    assert read_by(holder) == ("error", failed_outcome_text(_REFUSED))
    assert sent == ([("holders", "succeeded", "holder went on")] if door else [])
    assert await platform.waiting_outcomes() == ([] if door else [("finished", "holder went on")])
    assert await platform.live_steps("t") == []
    assert not await _owed(platform, question)


@_doors
async def test_a_refused_answers_end_is_given_up_at_the_bound_where_its_holder_stays_out_of_reach(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, door: bool
) -> None:
    sent = sent_to_doors(platform)
    holder_out_of_reach(platform, monkeypatch)
    question = await _refused_twice_out_of_reach(platform, door=door)
    assert sent == []
    assert await platform.waiting_outcomes() == []

    await _given_up_at_the_bound(platform, question)

    assert sent == ([("holders", "failed", _ABANDONED)] if door else [])
    assert await platform.waiting_outcomes() == ([] if door else [("failed", _ABANDONED)])
    assert not await _owed(platform, question)


async def test_a_refused_answer_a_caller_waited_on_is_owed_until_its_holder_is_back(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    holder_out_of_reach(platform, monkeypatch, times=2)
    with at_door("holders"):
        [question] = await held_call_paused_on_an_ask_that_refuses_red(platform, "caller")
    with pytest.raises(ConnectionError, match="the holder is out of reach"):
        await platform.resume(question, "red")
    with pytest.raises(ConnectionError, match="the holder is out of reach"):
        await platform.redeliver_resume(question)
    assert await _owed(platform, question)
    platform.stores.script(answer("holder went on"))

    await platform.redeliver_resume(question)

    assert sent == [("holders", "succeeded", "holder went on")]
    assert not await _owed(platform, question)


@pytest.mark.parametrize("parks", [True, False], ids=["parks-later", "never-parks"])
async def test_a_refused_answers_end_is_owed_to_a_run_that_has_not_parked_until_the_bound(
    platform: AskingPlatform, parks: bool
) -> None:
    sent, first = sent_to_doors(platform), LateParkingRun(platform, "first")
    with at_door("holders"):
        persons, callers = await held_call_paused_on_an_ask_that_refuses_red(platform, "user", "caller")
    platform.stores.script(answer("holder's own end"))
    with at_door("firsts"):
        async with a_run_of_another_driver("first", parked=False) as routing:
            await platform.resume(callers, "blue")
    await platform.redeliver_due()
    with pytest.raises(WaiterNotParkedError, match=routing.chain_key):
        await platform.answer(persons, "red")
    with pytest.raises(WaiterNotParkedError, match=routing.chain_key):
        await platform.redeliver_resume(persons)
    assert await _owed(platform, persons)

    if parks:
        await first.park(routing.chain_key)
        await platform.redeliver_resume(persons)
    else:
        await _given_up_at_the_bound(platform, persons)

    assert first.told == ([("failed", _REFUSED)] if parks else [])
    firsts_end = ("firsts", "succeeded", "first went on") if parks else ("firsts", "failed", _ABANDONED)
    assert sent == [("holders", "succeeded", "holder's own end"), firsts_end]
    assert not await _owed(platform, persons)


async def _let_pass(platform: AskingPlatform, *keys: str, time: timedelta) -> None:
    """Let ``time`` pass for each of ``keys`` of the pause index: what is left of its life is that much shorter."""
    for key in keys:
        left = await platform.stores.redis.ttl(key)
        await platform.stores.redis.expire(key, left - int(time.total_seconds()))


async def test_a_question_answered_long_before_the_last_one_of_its_step_is_still_held_when_that_is_answered(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: now + timedelta(days=90))
    monkeypatch.setattr(persist, "model_call_settings", lambda: SimpleNamespace(chained_park_horizon_cap_hours=24 * 90))
    asks = step(ask_call("c1", expiry_at=now + timedelta(hours=1)), ask_call("c2", expiry_at=now + timedelta(days=60)))
    platform.stores.script(asks)
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    soon, late = await platform.questions()
    await platform.answer(soon, "blue")
    index, key = pause_index(), thread_key(DURABLE, stored_thread_name("alice", "t"))
    [live] = await platform.live_steps("t")

    held = [index.entry_key(soon), index.entry_key(late), index.barrier_key(key, live)]
    await _let_pass(platform, *held, time=timedelta(days=50))
    platform.stores.script(answer("both are in"))
    await platform.answer(late, "green")

    assert await platform.waiting_outcomes() == [("finished", "both are in")]
