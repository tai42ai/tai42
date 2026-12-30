"""A held model call resumed by a run of another driver, which chains it under its own routing and waits for it: from
its answer on, the last of the step's or not, the call's end reaches the resumer and the run that held the call before
alike."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from tai42_contract.interactions import (
    ChainedResume,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
    declare_caller_ask_landing,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions.outcome_text import failed_outcome_text

from tai42_skeleton.interactions import kill, reaper
from tai42_skeleton.operations.model_call.pause import resume_tool

from ..._fakes.scripted_chat import answer
from ._another_driver import (
    DOOR_LANDS,
    NestedRun,
    a_run_of_another_driver,
    delivered_to,
    driver_of,
    held_call_paused_on,
    held_call_paused_on_an_ask_that_refuses_red,
    holder_out_of_reach,
    questions_of,
    read_by,
)
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "every_preset_has_an_owner", "access_control_off")

_ABANDONED = {"tai42:resume_abandoned": True}


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def test_the_resumer_is_handed_the_calls_end_and_the_holder_reads_it_too(platform: AskingPlatform) -> None:
    [question] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert read_by(holder) == ("success", "nested done")
    assert len(holder.sent) == 1


async def test_the_resumer_is_handed_the_calls_end_as_the_calls_output_map_shapes_it(platform: AskingPlatform) -> None:
    [question] = await held_call_paused_on(platform, "caller", output_map="{wrapped: .}")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on without it"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", {"wrapped": "nested done"})


async def test_the_holder_of_a_saved_call_reads_its_end_mapped_once(platform: AskingPlatform) -> None:
    [question] = await held_call_paused_on(platform, "user", output_map="{wrapped: .}")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    await platform.answer(question, "blue")

    assert read_by(holder) == ("success", '{"wrapped": "nested done"}')


async def test_the_holder_goes_on_under_its_doors_declaration_and_not_the_resumers(
    platform: AskingPlatform,
) -> None:
    [question] = await held_call_paused_on(platform, "caller")
    platform.stores.script(answer("nested done"))
    platform.stores.script(step(ask_call("c2", to="caller")))

    async with a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    [_first, second] = await platform.questions()
    assert await platform.standing() == [second]
    state = await platform.store.get_state(platform.redis, second)
    assert state is not None
    assert state.request.caller_ask_landing == DOOR_LANDS


async def test_the_failed_end_of_a_call_taken_over_is_raised_to_the_resumer(platform: AskingPlatform) -> None:
    [question] = await held_call_paused_on(platform, "caller")
    platform.stores.script(ConnectionError("the provider is out of reach"))
    holder = platform.stores.script(answer("went on without it"))

    async with a_run_of_another_driver():
        with pytest.raises(RunTerminalFailed) as raised:
            await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert raised.value.outcome["error_type"] == "ProviderRefusalError"
    assert read_by(holder) == ("error", failed_outcome_text(raised.value.outcome))


async def test_a_holder_that_ends_failed_once_told_leaves_the_resumer_the_calls_own_end(
    platform: AskingPlatform,
) -> None:
    [question] = await held_call_paused_on(platform, "caller")
    [holding] = await platform.waiting_on(question)
    platform.stores.script(answer("nested done"))
    platform.stores.script(ConnectionError("the holder's provider is out of reach"))

    async with a_run_of_another_driver() as routing:
        outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert await platform.live_steps("n") == []
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value) == ("terminal", "nested done")
    assert [waiter.routing for waiter in nested_end.waiters] == [holding, routing]
    assert nested_end.served == {holding.chain_key}
    [holders_end] = await platform.ends("t")
    assert (holders_end.resolution, holders_end.waiters) == ("terminal", ())
    assert isinstance(holders_end.value, RunFailed)
    assert holders_end.value.outcome["error_type"] == "ProviderRefusalError"


async def test_a_holder_out_of_reach_leaves_the_resumer_the_raise_and_is_told_the_calls_end_by_the_next_delivery(
    monkeypatch: pytest.MonkeyPatch, platform: AskingPlatform
) -> None:
    delivered = delivered_to(platform)
    [question] = await held_call_paused_on(platform, "caller")
    nested = platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    with monkeypatch.context() as patched:
        holder_out_of_reach(platform, patched)
        async with a_run_of_another_driver() as routing:
            with pytest.raises(ConnectionError, match="the holder is out of reach"):
                await platform.resume(question, "blue")

    assert await platform.live_steps("n") == []
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value) == ("terminal", "nested done")
    assert holder.sent == []
    await platform.redeliver_resume(question)
    assert read_by(holder) == ("success", "nested done")
    assert delivered == [(routing.chain_key, "succeeded", "nested done")]
    assert (len(nested.sent), len(holder.sent)) == (1, 1)


async def test_a_holder_of_another_driver_whose_delivery_tool_raises_its_failed_end_leaves_the_resumer_the_calls_end(
    platform: AskingPlatform,
) -> None:
    told: list[tuple[str, Any]] = []

    @platform.app.tools.tool(force=True, name="holder_deliver", meta={TOOL_META_PAUSES: True})
    async def holder_deliver(chain_token: str, status: str, result: Any) -> Any:
        """Go on with the held call's end, and fail."""
        told.append((status, result))
        raise RunTerminalFailed({"holder": "failed"})

    platform.stores.script(step(ask_call("n1", to="caller")))
    async with a_run_of_another_driver("holder", DOOR_LANDS):
        paused = await platform.run(input={"text": "go"}, thread="n", checkpoint_provider=DURABLE, tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("nested done"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(question, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert told == [("succeeded", "nested done")]
    assert await platform.live_steps("n") == []


async def test_an_answer_that_leaves_a_question_open_waits_for_the_calls_end_beside_its_holder(
    platform: AskingPlatform,
) -> None:
    delivered = delivered_to(platform)
    callers, persons = await held_call_paused_on(platform, "caller", "user", output_map="{wrapped: .}")

    async with a_run_of_another_driver() as routing:
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()

    assert outcome.kind == "parked"
    assert delivered == []

    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    await platform.answer(persons, "round")

    assert delivered == [(routing.chain_key, "succeeded", {"wrapped": "nested done"})]
    assert read_by(holder) == ("success", '{"wrapped": "nested done"}')
    assert len(holder.sent) == 1


async def test_the_end_of_a_call_taken_over_that_its_holder_was_not_there_for_is_delivered_again_as_it_was(
    platform: AskingPlatform,
) -> None:
    delivered = delivered_to(platform, out_of_reach=1)
    callers, persons = await held_call_paused_on(platform, "caller", "user", output_map="{wrapped: .}")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    await platform.redeliver_due()
    nested = platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on with it"))

    with pytest.raises(ConnectionError, match="other is out of reach"):
        await platform.answer(persons, "round")
    await platform.redeliver_resume(persons)

    assert delivered == [(routing.chain_key, "succeeded", {"wrapped": "nested done"})] * 2
    assert len(nested.sent) == 1
    assert not await platform.store.continuation_due_present(platform.redis, persons)


async def test_of_two_resumers_in_turn_each_gets_the_end_and_so_does_the_holder(platform: AskingPlatform) -> None:
    to_first, to_second = delivered_to(platform, "first"), delivered_to(platform, "second")
    one, two, persons = await held_call_paused_on(platform, "caller", "caller", "user")
    async with a_run_of_another_driver("first") as first:
        await platform.resume(one, "blue")
    await platform.redeliver_due()

    async with a_run_of_another_driver("second") as second:
        await platform.resume(two, "green")
    await platform.redeliver_due()

    assert to_first == to_second == []
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    await platform.answer(persons, "round")
    assert to_first == [(first.chain_key, "succeeded", "nested done")]
    assert to_second == [(second.chain_key, "succeeded", "nested done")]
    assert read_by(holder) == ("success", "nested done")
    assert len(holder.sent) == 1


async def test_a_resumer_that_gives_the_last_answer_is_handed_the_end_and_the_one_before_it_is_fired_it(
    platform: AskingPlatform,
) -> None:
    to_first, to_second = delivered_to(platform, "first"), delivered_to(platform, "second")
    one, two = await held_call_paused_on(platform, "caller", "caller", output_map="{wrapped: .}")
    async with a_run_of_another_driver("first") as first:
        await platform.resume(one, "blue")
    await platform.redeliver_due()
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))

    async with a_run_of_another_driver("second"):
        outcome = await platform.resume(two, "green")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", {"wrapped": "nested done"})
    assert to_first == [(first.chain_key, "succeeded", {"wrapped": "nested done"})]
    assert to_second == []
    assert read_by(holder) == ("success", '{"wrapped": "nested done"}')
    assert len(holder.sent) == 1


async def test_a_resumer_that_gives_both_answers_is_handed_the_end_and_fired_nothing(platform: AskingPlatform) -> None:
    delivered = delivered_to(platform)
    one, two = await held_call_paused_on(platform, "caller", "caller")
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on without it"))

    async with a_run_of_another_driver():
        first = await platform.resume(one, "blue")
        last = await platform.resume(two, "green")
    await platform.redeliver_due()

    assert (first.kind, last.kind, last.result) == ("asks", "result", "nested done")
    assert delivered == []
    assert len(holder.sent) == 1


async def _waits_until(routing: ChainedResume) -> datetime | None:
    """The deadline the run of another driver parked under ``routing`` waits to."""
    barrier = await driver_of(routing.asked_by[0]).index.read_barrier(routing.chain_key, routing.chain_key)
    assert barrier is not None
    return barrier.deadlines[routing.chain_key]


async def test_a_call_taken_over_that_asks_again_moves_its_resumers_wait_out_then_fires_it_its_end(
    platform: AskingPlatform,
) -> None:
    delivered = delivered_to(platform)
    callers, persons = await held_call_paused_on(platform, "caller", "user", output_map="{wrapped: .}")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    await platform.redeliver_due()
    later = datetime.now(UTC) + timedelta(hours=5)
    platform.stores.script(step(ask_call("n3", expiry_at=later)))

    await platform.answer(persons, "round")

    assert delivered == []
    assert await _waits_until(routing) == later
    [again] = await questions_of(platform, "n3?")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on with it"))
    await platform.answer(again, "big")
    assert delivered == [(routing.chain_key, "succeeded", {"wrapped": "nested done"})]


async def test_a_resumer_handed_a_call_that_asks_again_is_fired_its_mapped_end(platform: AskingPlatform) -> None:
    delivered = delivered_to(platform)
    [callers] = await held_call_paused_on(platform, "caller", output_map="{wrapped: .}")
    platform.stores.script(step(ask_call("n2")))
    async with a_run_of_another_driver() as routing:
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()
    assert outcome.kind == "parked"
    assert delivered == []
    [again] = await questions_of(platform, "n2?")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on with it"))

    await platform.answer(again, "round")

    assert delivered == [(routing.chain_key, "succeeded", {"wrapped": "nested done"})]


async def test_a_new_deadline_of_a_call_the_taken_over_call_holds_reaches_its_new_holder(
    platform: AskingPlatform,
) -> None:
    delivered = delivered_to(platform)
    await platform.saved_call("inner", tools=["ask"], thread="i", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("inner", input={"text": "ask"}), ask_call("c2", to="caller")))
    platform.stores.script(step(ask_call("i1")))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["inner", "ask"])
    callers, persons = await questions_of(platform, "c2?", "i1?")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    await platform.redeliver_due()
    later = datetime.now(UTC) + timedelta(hours=5)
    platform.stores.script(step(ask_call("i2", expiry_at=later)))

    await platform.answer(persons, "round")

    assert delivered == []
    assert await _waits_until(routing) == later


async def test_the_holder_takes_the_resumers_chain_for_its_own_neither_at_its_end_nor_while_it_is_paused(
    platform: AskingPlatform,
) -> None:
    """The holder of the call holds a call of its own and has a question of its own open: the resumer waits for the
    call alone, so the holder's end goes where it went before."""
    delivered = delivered_to(platform)
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    await platform.saved_call("middle", tools=["nested", "ask"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "between"})))
    platform.stores.script(step(tool_call("nested", input={"text": "ask"}), ask_call("m2")))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["middle"])
    callers, persons = await questions_of(platform, "n1?", "m2?")
    platform.stores.script(answer("nested done"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert await platform.live_steps("t") != []
    platform.stores.script(answer("middle done"))
    platform.stores.script(answer("outer done"))
    await platform.answer(persons, "round")
    assert delivered == []
    assert platform.tool_lines("t") == ["middle done"]
    assert await platform.waiting_outcomes() == [("finished", "outer done")]


async def test_the_end_of_the_holder_reaches_the_run_that_holds_it(platform: AskingPlatform) -> None:
    await platform.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "between"})))
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["middle"])
    [callers] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("middle went on"))
    platform.stores.script(answer("outer done"))

    async with a_run_of_another_driver():
        outcome = await platform.resume(callers, "blue")
    await platform.redeliver_due()

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert platform.tool_lines("t") == ["middle went on"]


async def _given_up_on(platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, question: str) -> None:
    """Answer ``question`` while its call cannot be resumed, until the platform gives the answer up."""

    async def _out_of_reach(*_arguments: Any) -> Any:
        raise ConnectionError("out of reach")

    with monkeypatch.context() as patched:
        patched.setattr(resume_tool, "resume_model_call", _out_of_reach)
        with pytest.raises(ConnectionError, match="out of reach"):
            await platform.answer(question, "round")
    await platform.let_resume_lapse(question)
    await reaper.redeliver_due_continuations_once()


async def test_a_give_up_on_a_call_taken_over_reaches_its_resumer_and_its_holder(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivered = delivered_to(platform)
    callers, persons = await held_call_paused_on(platform, "caller", "user")
    holder = platform.stores.script(answer("went on without it"))
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    await platform.redeliver_due()

    await _given_up_on(platform, monkeypatch, persons)

    assert delivered == [(routing.chain_key, "failed", _ABANDONED)]
    assert await platform.live_steps("n") == []
    assert read_by(holder) == ("error", failed_outcome_text(_ABANDONED))
    assert len(holder.sent) == 1


async def test_a_resumer_of_a_call_the_platform_gave_up_on_reads_that_the_call_failed(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier, delivered = delivered_to(platform, "first"), delivered_to(platform)
    one, two, persons = await held_call_paused_on(platform, "caller", "caller", "user")
    holder = platform.stores.script(answer("went on without it"))
    async with a_run_of_another_driver("first") as first:
        await platform.resume(one, "blue")
    await platform.redeliver_due()
    await _given_up_on(platform, monkeypatch, persons)

    async with a_run_of_another_driver():
        with pytest.raises(RunTerminalFailed) as raised:
            await platform.resume(two, "green")

    assert raised.value.outcome == _ABANDONED
    assert earlier == [(first.chain_key, "failed", _ABANDONED)]
    assert delivered == []
    assert len(holder.sent) == 1


async def test_a_resumer_whose_answer_is_refused_reads_that_the_call_failed_and_so_does_its_holder(
    platform: AskingPlatform,
) -> None:
    question, _persons = await held_call_paused_on_an_ask_that_refuses_red(platform, "caller", "user")
    holder = platform.stores.script(answer("went on without it"))

    async with a_run_of_another_driver():
        with pytest.raises(RunTerminalFailed) as raised:
            await platform.resume(question, "red")

    assert raised.value.outcome["preset"] == "picky"
    assert read_by(holder) == ("error", failed_outcome_text(raised.value.outcome))
    assert await platform.waiting_outcomes() == [("finished", "went on without it")]
    assert not await platform.store.continuation_due_present(platform.redis, question)


async def test_a_resumer_whose_answer_is_refused_once_the_call_has_failed_reads_the_calls_own_failure(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question, persons = await held_call_paused_on_an_ask_that_refuses_red(platform, "caller", "user")
    holder = platform.stores.script(answer("went on without it"))
    await _given_up_on(platform, monkeypatch, persons)

    async with a_run_of_another_driver():
        with pytest.raises(RunTerminalFailed) as raised:
            await platform.resume(question, "red")

    assert raised.value.outcome == _ABANDONED
    assert len(holder.sent) == 1


async def _three_days_pass(platform: AskingPlatform) -> None:
    """Drop from the pause index's store every key that lives three days or less."""
    store = platform.stores.redis
    for key in [key async for key in store.scan_iter("*")]:
        if 0 <= await store.ttl(key) <= timedelta(days=3).total_seconds():
            await store.delete(key)


@pytest.mark.parametrize("asks_again", [False, True], ids=["partial-answer", "last-answer-then-asks-again"])
async def test_a_kill_long_after_the_call_was_taken_over_completes(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch, asks_again: bool
) -> None:
    delivered_to(platform)
    callers, *others = await held_call_paused_on(platform, *(["caller"] if asks_again else ["caller", "user"]))
    if asks_again:
        platform.stores.script(step(ask_call("again")))
    platform.stores.script(answer("went on without it"))
    async with a_run_of_another_driver():
        await platform.resume(callers, "blue")
    await platform.redeliver_due()
    persons = (await questions_of(platform, "again?"))[0] if asks_again else others[0]

    await _three_days_pass(platform)
    await platform.cancel(persons)

    assert await platform.store.read_kill_due(platform.redis, persons) is None
    assert await platform.live_steps("n") == []


async def _redeliver_kill(platform: AskingPlatform, question: str) -> None:
    """Let the platform redeliver the kill of ``question``'s run."""
    assert await platform.store.read_kill_due(platform.redis, question) is not None
    await platform.redis.zadd(platform.store.kill_due_index_key, {question: 0})
    await reaper.redeliver_due_kills_once()


async def test_a_kill_of_a_call_taken_over_ends_its_own_step_then_tells_the_run_of_another_door_it_failed(
    platform: AskingPlatform,
) -> None:
    delivered = delivered_to(platform, out_of_reach=1)
    callers, persons = await held_call_paused_on(platform, "caller", "user")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")

    await platform.cancel(persons)

    assert await platform.live_steps("n") == []
    assert len(delivered) == 1
    await _redeliver_kill(platform, persons)
    assert [(key, status) for key, status, _end in delivered] == [(routing.chain_key, "failed")] * 2
    assert driver_of("other").ended == []
    assert await platform.store.read_kill_due(platform.redis, persons) is None


async def test_a_kill_after_the_end_is_recorded_tells_the_run_it_is_owed_to_that_end(platform: AskingPlatform) -> None:
    delivered = delivered_to(platform, out_of_reach=1)
    callers, persons = await held_call_paused_on(platform, "caller", "user")
    async with a_run_of_another_driver() as routing:
        await platform.resume(callers, "blue")
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on without it"))
    with pytest.raises(ConnectionError, match="other is out of reach"):
        await platform.answer(persons, "round")
    [owed] = await platform.ends("n")
    assert routing.chain_key not in owed.served

    await kill.kill_park(platform.redis, platform.store, persons, None, reason="thread_deleted")

    assert delivered == [(routing.chain_key, "succeeded", "nested done")] * 2
    assert driver_of("other").ended == []
    assert await platform.ends("n") == []
    assert await platform.store.read_kill_due(platform.redis, persons) is None


async def _outermost_ends_once(platform: AskingPlatform, question: str) -> None:
    """The last answer ends the held call, its holder, the run that waits for it, and the two calls that run is nested
    in."""
    platform.stores.script(answer("nested done"))
    holder = platform.stores.script(answer("went on with it"))
    mid = platform.stores.script(answer("mid done"))
    top = platform.stores.script(answer("top done"))

    await platform.answer(question, "round")

    assert read_by(holder) == ("success", "nested done")
    assert read_by(mid) == ("success", "read nested done")
    assert read_by(top) == ("success", "mid done")
    assert (await platform.waiting_outcomes()).count(("finished", "top done")) == 1
    for thread in ("n", "t", "mid", "top"):
        assert await platform.live_steps(thread) == []


async def test_the_end_of_a_call_held_by_a_run_two_calls_deep_reaches_the_outermost(platform: AskingPlatform) -> None:
    held, last = await held_call_paused_on(platform, "caller", "user")
    question = await NestedRun(platform, held).start()
    await platform.answer(question, "yes")
    await platform.redeliver_due()

    await _outermost_ends_once(platform, last)


async def test_the_end_of_a_call_that_asks_again_held_by_a_run_two_calls_deep_reaches_the_outermost(
    platform: AskingPlatform,
) -> None:
    held, last = await held_call_paused_on(platform, "caller", "user")
    question = await NestedRun(platform, held).start()
    await platform.answer(question, "yes")
    await platform.redeliver_due()
    platform.stores.script(step(ask_call("again")))
    await platform.answer(last, "green")

    [again] = await questions_of(platform, "again?")
    await _outermost_ends_once(platform, again)


async def test_the_end_of_a_call_taken_over_by_its_last_answer_that_asks_again_reaches_the_outermost(
    platform: AskingPlatform,
) -> None:
    [held] = await held_call_paused_on(platform, "caller")
    question = await NestedRun(platform, held).start()
    platform.stores.script(step(ask_call("again")))
    await platform.answer(question, "yes")
    await platform.redeliver_due()

    [again] = await questions_of(platform, "again?")
    await _outermost_ends_once(platform, again)
