"""An answer a caller waits on stands until the end it brought is recorded and delivered: where that fails, the caller
reads the raise, and the platform's next delivery of the answer ends the call where its end is owed."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import SuspendedInteraction, declare_caller_ask_landing
from tai42_contract.presets import preset_output_failed_outcome
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_index import ParkIndex, ResolutionRecord
from tai42_kit.time_testing import wait_reached

from ..._fakes.scripted_chat import ScriptedChatModel
from ._another_driver import (
    DOOR_LANDS,
    a_run_of_another_driver,
    at_door,
    delivered_to,
    held_call_paused_on,
    held_call_paused_on_an_ask_that_refuses_red,
    questions_of,
    read_by,
    register_ask_that_refuses_red,
    sent_to_doors,
)
from ._asking_platform import AskingPlatform, answer, ask_call, asking_platform, step, tool_call
from ._lost_drive import cut_off
from ._rig import DURABLE, HeldTool
from ._state_bound import state_bound_door, updates_out_of_reach

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

#: Who answers and waits: a run of another driver that takes the call over, or a caller that chains nothing.
_whoever_waits = pytest.mark.parametrize("chained", [True, False], ids=["chained", "unchained"])


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


def _waiting(platform: AskingPlatform, chained: bool) -> contextlib.AbstractAsyncContextManager[Any]:
    """A parked run of another driver that waits for the call's end, told it as it comes; or no one."""
    if not chained:
        return contextlib.nullcontext()
    delivered_to(platform)
    return a_run_of_another_driver()


async def _own_call_paused_on_a(platform: AskingPlatform, to: str, *tools: str) -> str:
    """A saved call on ``n`` started at the state-bound door ``own``, held by no run, paused on a question to ``to``;
    it reaches ``tools`` beside ``ask``."""
    await platform.saved_call("own", tools=["ask", *tools], thread="n", checkpoint_provider=DURABLE)
    platform.stores.script(step(ask_call("n1", to=to)))
    with state_bound_door("own"), declare_caller_ask_landing(DOOR_LANDS):
        assert isinstance(await platform.run("own", input={"text": "go"}), SuspendedInteraction)
    [question] = await questions_of(platform, "n1?")
    return question


async def _call_paused_on_an_ask_that_refuses_red(platform: AskingPlatform) -> str:
    """A call on ``n`` paused on a caller's question alone, whose output map refuses the answer ``red``."""
    await register_ask_that_refuses_red(platform)
    platform.stores.script(step({**ask_call("n1", to="caller"), "name": "picky"}))
    await platform.run(input={"text": "go"}, thread="n", checkpoint_provider=DURABLE, tools=["picky"])
    [question] = await questions_of(platform, "n1?")
    return question


def _first_end_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pause index refuses the first end written to it."""
    finalize, refused = ParkIndex.finalize, False

    async def _finalize(self: ParkIndex, *args: Any, **kwargs: Any) -> ResolutionRecord:
        nonlocal refused
        if not refused:
            refused = True
            raise ConnectionError("the pause index is out of reach")
        return await finalize(self, *args, **kwargs)

    monkeypatch.setattr(ParkIndex, "finalize", _finalize)


def _first_repark_not_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pause index refuses the first write of a step that replaces the one a drive held."""
    persist, refused = ParkIndex.persist, False

    async def _persist(self: ParkIndex, **kwargs: Any) -> None:
        nonlocal refused
        if kwargs.get("replaces") is not None and not refused:
            refused = True
            raise ConnectionError("the pause index is out of reach")
        await persist(self, **kwargs)

    monkeypatch.setattr(ParkIndex, "persist", _persist)


def _a_repeated_request(platform: AskingPlatform) -> ScriptedChatModel:
    """The model a further drive is built with: sent nothing where the thread has ended."""
    return platform.stores.script(answer("asked again"))


async def _owed(platform: AskingPlatform, question: str) -> bool:
    return await platform.store.continuation_due_present(platform.redis, question)


@_whoever_waits
async def test_an_end_whose_updates_fail_reaches_its_door_by_the_answers_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, chained: bool
) -> None:
    sent, updated_from = sent_to_doors(platform), updates_out_of_reach(monkeypatch, 1)
    question = await _own_call_paused_on_a(platform, "caller")
    platform.stores.script(answer("own done"))
    repeated = _a_repeated_request(platform)
    async with _waiting(platform, chained):
        with pytest.raises(ConnectionError, match="state store"):
            await platform.resume(question, "blue")
    assert await _owed(platform, question)

    await platform.redeliver_resume(question)

    assert sent == [("own", "succeeded", "own done")]
    assert updated_from == ["own done", "own done"]
    assert repeated.sent == []
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)


async def test_a_holder_whose_updates_fail_ends_at_its_door_by_the_answers_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, 1)
    with state_bound_door("holders"):
        [question] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("holder done"))
    repeated = _a_repeated_request(platform)
    with pytest.raises(ConnectionError, match="state store"):
        await platform.resume(question, "blue")

    await platform.redeliver_resume(question)

    assert sent == [("holders", "succeeded", "holder done")]
    assert repeated.sent == []
    assert await platform.live_steps("t") == []
    assert not await _owed(platform, question)


@_whoever_waits
async def test_an_end_whose_write_fails_reaches_its_door_by_the_answers_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, chained: bool
) -> None:
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, 0)
    question = await _own_call_paused_on_a(platform, "caller")
    _first_end_not_recorded(monkeypatch)
    platform.stores.script(answer("own done"))
    repeated = _a_repeated_request(platform)
    async with _waiting(platform, chained):
        with pytest.raises(ConnectionError, match="pause index"):
            await platform.resume(question, "blue")

    await platform.redeliver_resume(question)

    assert sent == [("own", "succeeded", "own done")]
    assert repeated.sent == []
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)


async def test_a_persons_answer_whose_end_is_not_recorded_raises_as_it_is_and_is_delivered_again(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, 0)
    question = await _own_call_paused_on_a(platform, "user")
    _first_end_not_recorded(monkeypatch)
    platform.stores.script(answer("own done"))
    repeated = _a_repeated_request(platform)
    with pytest.raises(ConnectionError, match="pause index"):
        await platform.answer(question, "blue")

    await platform.redeliver_resume(question)

    assert sent == [("own", "succeeded", "own done")]
    assert repeated.sent == []
    assert not await _owed(platform, question)


@_whoever_waits
async def test_a_refused_answer_whose_failed_end_is_not_recorded_fails_the_call_by_its_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, chained: bool
) -> None:
    sent = sent_to_doors(platform)
    with at_door("holders"):
        question, _persons = await held_call_paused_on_an_ask_that_refuses_red(platform, "caller", "user")
    _first_end_not_recorded(monkeypatch)
    holder = platform.stores.script(answer("went on without it"))
    async with _waiting(platform, chained):
        with pytest.raises(ConnectionError, match="pause index"):
            await platform.resume(question, "red")
    assert holder.sent == []
    assert len(await platform.live_steps("n")) == 1

    await platform.redeliver_resume(question)

    refused = preset_output_failed_outcome("picky", "preset 'picky' output map failed")
    assert read_by(holder) == ("error", failed_outcome_text(refused))
    assert sent == [("holders", "succeeded", "went on without it")]
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)


@pytest.mark.parametrize(("payload", "status"), [("blue", "succeeded"), ("red", "failed")])
async def test_an_end_its_holder_could_not_take_is_delivered_by_the_answers_next_delivery(
    platform: AskingPlatform, payload: str, status: str
) -> None:
    delivered = delivered_to(platform, out_of_reach=1)
    async with a_run_of_another_driver(landing=DOOR_LANDS) as holder:
        question = await _call_paused_on_an_ask_that_refuses_red(platform)
    platform.stores.script(answer("own done"))
    with pytest.raises(ConnectionError, match="other is out of reach"):
        await platform.resume(question, payload)
    assert await platform.live_steps("n") == []

    await platform.redeliver_resume(question)

    first, second = delivered
    assert first == second
    assert first[:2] == (holder.chain_key, status)
    assert not await _owed(platform, question)


async def test_a_run_whose_next_pause_is_not_written_ends_failed_by_the_answers_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, 0)
    question = await _own_call_paused_on_a(platform, "caller")
    _first_repark_not_written(monkeypatch)
    platform.stores.script(step(ask_call("n2")))
    with pytest.raises(ConnectionError, match="pause index"):
        await platform.resume(question, "blue")
    assert len(await platform.standing()) == 1
    repeated = _a_repeated_request(platform)

    await platform.redeliver_resume(question)

    assert repeated.sent == []
    [(door, status, outcome)] = sent
    assert (door, status) == ("own", "failed")
    assert cut_off(outcome)
    assert await platform.standing() == []
    assert not await _owed(platform, question)
    assert await platform.live_steps("n") == []


async def test_a_cancelled_caller_whose_calls_end_is_not_recorded_ends_the_call_failed_by_its_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, 0)
    question = await _own_call_paused_on_a(platform, "caller", "slow")
    _first_end_not_recorded(monkeypatch)
    platform.stores.script(step(tool_call("slow")))
    repeated = _a_repeated_request(platform)
    visiting = asyncio.create_task(platform.resume(question, "blue"))
    await wait_reached(held.running, "the resumed run's slow tool")
    visiting.cancel()
    with pytest.raises(ConnectionError, match="pause index"):
        await visiting
    held.released.set()

    await platform.redeliver_resume(question)

    [(door, status, outcome)] = sent
    assert (door, status) == ("own", "failed")
    assert cut_off(outcome)
    assert repeated.sent == []
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)


async def test_updates_that_always_fail_end_a_call_that_recorded_no_end_as_failed_and_its_door_hears_of_it_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = sent_to_doors(platform)
    updates_out_of_reach(monkeypatch, None)
    question = await _own_call_paused_on_a(platform, "caller")
    platform.stores.script(answer("own done"))
    async with _waiting(platform, chained=True):
        with pytest.raises(ConnectionError, match="state store"):
            await platform.resume(question, "blue")
    assert len(await platform.live_steps("n")) == 1
    assert await _owed(platform, question)

    for _attempt in range(2):
        await platform.let_resume_lapse(question)
        await platform.redeliver_due()

    assert sent == [("own", "failed", {"tai42:resume_abandoned": True})]
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)


async def test_a_recorded_end_whose_updates_still_fail_at_its_bound_stays_owed_and_reaches_its_door_once_they_land(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, updated_from = sent_to_doors(platform), updates_out_of_reach(monkeypatch, 3)
    question = await _own_call_paused_on_a(platform, "user")
    platform.stores.script(answer("own done"))
    repeated = _a_repeated_request(platform)
    with pytest.raises(ConnectionError, match="state store"):
        await platform.answer(question, "blue")
    assert await platform.live_steps("n") == []

    for _attempt in range(2):
        await platform.let_resume_lapse(question)
        await platform.redeliver_due()
    assert sent == []
    assert await _owed(platform, question)

    await platform.let_give_up_retry(question)
    await platform.redeliver_due()

    assert sent == [("own", "succeeded", "own done")]
    assert updated_from == ["own done"] * 4
    assert repeated.sent == []
    assert not await _owed(platform, question)


def _out_of_reach_once(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
    """The first call of ``owner``'s ``name`` raises ``ConnectionError``; every later one runs as it is."""
    real, raised = getattr(owner, name), []

    def _once() -> None:
        if not raised:
            raised.append(name)
            raise ConnectionError(f"{name} is out of reach")

    if asyncio.iscoroutinefunction(real):

        async def _async_once(*args: Any, **kwargs: Any) -> Any:
            _once()
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, _async_once)
        return

    def _sync_once(*args: Any, **kwargs: Any) -> Any:
        _once()
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, _sync_once)


@pytest.mark.parametrize(
    ("owner", "name"),
    [
        (ParkIndex, "read_entry"),
        (ParkIndex, "buffer"),
        (ParkIndex, "claim"),
        (ParkIndex, "read_barrier"),
    ],
    ids=["read-entry", "buffer", "claim", "read-barrier"],
)
async def test_a_raise_before_the_end_is_recorded_leaves_the_answer_due_now_and_its_redelivery_tells_the_holder_and_its_door(  # noqa: E501
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str
) -> None:
    sent = sent_to_doors(platform)
    with at_door("holders"):
        [question] = await held_call_paused_on(platform, "caller")
    _out_of_reach_once(monkeypatch, owner, name)
    before = datetime.now(UTC)

    with pytest.raises(ConnectionError, match=f"{name} is out of reach"):
        await platform.resume(question, "blue")

    due_at = await platform.redis.zscore(platform.store.continuation_due_index_key, question)
    assert due_at is not None
    assert due_at <= (before + timedelta(seconds=1)).timestamp() * 1000
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    await platform.redeliver_resume(question)

    assert read_by(holder) == ("success", "nested done")
    assert sent == [("holders", "succeeded", "went on with it")]
    assert await platform.live_steps("n") == []
    assert not await _owed(platform, question)
