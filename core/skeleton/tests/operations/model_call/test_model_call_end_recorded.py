"""The end of a run nested in a model call is recorded on its own step before it is delivered to the call that holds it:
whatever the holder then does, the nested step has ended, and a delivery cut off is made again."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tai42_contract.interactions import (
    ChainedResume,
    ResumeHandedOff,
    RunFailed,
    RunTerminalFailed,
    SuspendedInteraction,
)
from tai42_contract.tools import TOOL_META_PAUSES
from tai42_kit.interactions import park_wait
from tai42_kit.interactions.outcome_text import failed_outcome_text
from tai42_kit.interactions.park_adoption import fire_terminal_chain
from tai42_kit.interactions.park_index import ResolutionRecord
from tai42_kit.time_testing import STAYS_CLEAR_S, park_until, wait_reached

from tai42_skeleton.interactions import continuation
from tai42_skeleton.operations.model_call.pause import resume
from tai42_skeleton.operations.model_call.pause.index import pause_index

from ..._fakes.scripted_chat import answer
from ._another_driver import DOOR_LANDS, a_run_of_another_driver
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, tool_call
from ._rig import DURABLE, HeldTool

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

_NO_PROVIDER = "the outer provider is out of reach"
_REFUSED = {
    "status": "error",
    "error_type": "ProviderRefusalError",
    "error": f"the model refused the request: {_NO_PROVIDER}",
}


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    async with asking_platform(monkeypatch, fake_redis) as started:
        yield started


async def _holding_a_nested_question(
    platform: AskingPlatform, *tools: str, to: str = "user", minted: bool = False
) -> tuple[str, ChainedResume]:
    """A call on thread ``t`` holding a saved call, on ``n`` or on a thread ``minted`` for it, paused on a question: the
    question, and the chain the call is under."""
    thread = {} if minted else {"thread": "n", "checkpoint_provider": DURABLE}
    await platform.saved_call("nested", tools=["ask", *tools], **thread)
    platform.stores.script(step(tool_call("nested", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1", to=to)))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    [chain] = await platform.waiting_on(question)
    return question, chain


def _routings(record: ResolutionRecord) -> tuple[ChainedResume, ...]:
    """The routings of the runs ``record``'s end is owed to."""
    return tuple(waiter.routing for waiter in record.waiters)


async def test_a_nested_runs_end_whose_outer_call_then_fails_ends_the_nested_step(platform: AskingPlatform) -> None:
    question, chain = await _holding_a_nested_question(platform)
    platform.stores.script(answer("nested done"))
    platform.stores.script(ConnectionError(_NO_PROVIDER))

    await platform.answer(question, "blue")

    assert await platform.waiting_outcomes() == [("failed", _REFUSED)]
    assert await platform.live_steps("n") == []
    assert await platform.live_steps("t") == []
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value, _routings(nested_end)) == ("terminal", "nested done", (chain,))


async def test_a_nested_runs_end_is_recorded_with_the_chain_it_is_owed_along_before_it_is_fired(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question, chain = await _holding_a_nested_question(platform)
    fire, seen = fire_terminal_chain, []

    async def _fired(routing: ChainedResume, notice: Any, *, notes: Any) -> Any:
        if routing == chain:
            [record] = await platform.ends("n")
            seen.append((record.resolution, record.value, _routings(record), await platform.live_steps("n")))
        return await fire(routing, notice, notes=notes)

    monkeypatch.setattr(park_wait, "fire_terminal_chain", _fired)
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("outer done"))

    await platform.answer(question, "blue")

    assert seen == [("terminal", "nested done", (chain,), [])]
    assert await platform.waiting_outcomes() == [("finished", "outer done")]


async def test_a_redelivered_answer_of_a_nested_run_whose_fire_was_cut_fires_its_end_again_once(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question, _chain = await _holding_a_nested_question(platform)
    nested = platform.stores.script(answer("nested done"))

    async def _cut(_routing: ChainedResume, _notice: Any, *, notes: Any) -> Any:
        raise ConnectionError("the worker was lost in the fire")

    with monkeypatch.context() as patched:
        patched.setattr(park_wait, "fire_terminal_chain", _cut)
        with pytest.raises(ConnectionError, match="the worker was lost in the fire"):
            await platform.answer(question, "blue")
    assert await platform.store.continuation_due_present(platform.redis, question)
    assert await platform.waiting_outcomes() == []
    holder = platform.stores.script(answer("outer done"))

    await platform.redeliver_resume(question)

    assert await platform.waiting_outcomes() == [("finished", "outer done")]
    assert not await platform.store.continuation_due_present(platform.redis, question)
    assert (len(nested.sent), len(holder.sent)) == (1, 1)
    assert platform.tool_lines("t") == ["nested done"]


async def test_the_outermost_failure_through_two_levels_ends_every_step(platform: AskingPlatform) -> None:
    await platform.saved_call("inner", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
    await platform.saved_call("middle", tools=["inner"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "between"})))
    platform.stores.script(step(tool_call("inner", input={"text": "ask"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["middle"])
    assert isinstance(paused, SuspendedInteraction)
    [question] = await platform.questions()
    platform.stores.script(answer("inner done"))
    platform.stores.script(answer("middle done"))
    platform.stores.script(ConnectionError(_NO_PROVIDER))

    await platform.answer(question, "blue")

    assert await platform.waiting_outcomes() == [("failed", _REFUSED)]
    assert [await platform.live_steps(thread) for thread in ("n", "m", "t")] == [[], [], []]
    ends = {thread: await platform.ends(thread) for thread in ("n", "m", "t")}
    assert [(end.resolution, end.value) for end in ends["n"]] == [("terminal", "inner done")]
    assert [(end.resolution, end.value) for end in ends["m"]] == [("terminal", "middle done")]
    state = await platform.store.get_state(platform.redis, question)
    assert state is not None
    failed = RunFailed(outcome=_REFUSED, run_delivery_id=state.request.run_delivery_id)
    assert [(end.resolution, end.value) for end in ends["t"]] == [("terminal", failed)]


async def test_a_minted_nested_thread_is_finished_though_its_holder_then_fails(platform: AskingPlatform) -> None:
    question, _chain = await _holding_a_nested_question(platform, minted=True)
    entry = await pause_index().read_entry(question)
    assert entry is not None
    platform.stores.script(answer("nested done"))
    platform.stores.script(ConnectionError(_NO_PROVIDER))
    assert platform.stores.finished == []

    await platform.answer(question, "blue")

    assert platform.stores.finished == [(entry["provider"], entry["stored_name"])]
    assert await pause_index().live_steps(entry["thread_key"]) == []


async def test_a_cancelled_resume_records_its_end_and_its_holder_is_told_by_a_delivery_due_at_once(
    platform: AskingPlatform,
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    question, chain = await _holding_a_nested_question(platform, "slow", to="caller")
    platform.stores.script(step(tool_call("slow", "n2")))
    holder = platform.stores.script(answer("went on without it"))
    resuming = asyncio.create_task(platform.resume(question, "blue"))
    await wait_reached(held.running, "the resumed run's tool call")

    resuming.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resuming

    aborted = {"status": "aborted", "reason": "CancelledError"}
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value, _routings(nested_end)) == (
        "aborted",
        RunFailed(outcome=aborted),
        (chain,),
    )
    assert holder.sent == []
    await platform.redeliver_due()
    assert len(holder.sent) == 1
    assert platform.tool_lines("t") == [failed_outcome_text(aborted)]
    assert await platform.live_steps("t") == []


async def test_a_resume_cancelled_again_while_its_holder_is_told_still_tells_it(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    question, _chain = await _holding_a_nested_question(platform, "slow", to="caller")
    platform.stores.script(step(tool_call("slow", "n2")))
    holder = platform.stores.script(answer("went on without it"))
    fire, telling, released = fire_terminal_chain, asyncio.Event(), asyncio.Event()
    cut: list[ChainedResume] = []

    async def _held_fire(routing: ChainedResume, notice: Any, *, notes: Any) -> Any:
        telling.set()
        try:
            await park_until(released)
        except asyncio.CancelledError:
            cut.append(routing)
            raise
        return await fire(routing, notice, notes=notes)

    monkeypatch.setattr(park_wait, "fire_terminal_chain", _held_fire)
    resuming = asyncio.create_task(platform.resume(question, "blue"))
    await wait_reached(held.running, "the resumed run's tool call")
    resuming.cancel()
    await asyncio.wait({resuming})
    delivering = asyncio.create_task(platform.redeliver_due())
    await wait_reached(telling, "the holder's notice")
    resuming.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resuming
    assert cut == []
    released.set()
    await delivering
    assert await platform.live_steps("t") == []
    assert len(holder.sent) == 1
    assert platform.tool_lines("t") == [failed_outcome_text({"status": "aborted", "reason": "CancelledError"})]


async def test_a_holders_failed_end_raised_by_the_fire_comes_back_as_the_outermost_outcome(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question, chain = await _holding_a_nested_question(platform)

    async def _holder_fails(_routing: ChainedResume, _notice: Any, *, notes: Any) -> Any:
        raise RunTerminalFailed({"holder": "failed"}, reply="Sorry, that did not work.")

    monkeypatch.setattr(park_wait, "fire_terminal_chain", _holder_fails)
    platform.stores.script(answer("nested done"))
    await platform.answer(question, "blue")
    assert await platform.waiting_outcomes() == [("failed", {"holder": "failed"})]
    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value, _routings(nested_end)) == ("terminal", "nested done", (chain,))
    assert nested_end.served == {chain.chain_key}


async def _cancelled_run_on(platform: AskingPlatform, tool: str, **arguments: Any) -> None:
    """Another run of ``tool`` that pauses on a question of its own and is cancelled."""
    platform.stores.script(step(ask_call("b1")))
    assert isinstance(await platform.run(tool, input={"text": "another run"}, **arguments), SuspendedInteraction)
    await platform.cancel((await platform.questions())[-1])


async def test_a_run_taken_down_leaves_the_undelivered_end_of_another_run_on_its_thread(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    on_t: dict[str, Any] = {"thread": "t", "checkpoint_provider": DURABLE, "tools": ["ask"]}
    platform.stores.script(step(ask_call("a1")))
    await platform.run(input={"text": "first run"}, **on_t)
    [question] = await platform.questions()

    async def _lost(*_arguments: Any, **_fields: Any) -> None:
        raise ConnectionError("the worker was lost before the delivery")

    with monkeypatch.context() as patched:
        patched.setattr(continuation, "deliver_run_outcome", _lost)
        platform.stores.script(answer("the first run's answer"))
        with pytest.raises(ConnectionError, match="the worker was lost before the delivery"):
            await platform.answer(question, "blue")

    await _cancelled_run_on(platform, "model_call", **on_t)
    await platform.redeliver_resume(question)

    assert ("finished", "the first run's answer") in await platform.waiting_outcomes()
    assert sorted(end.resolution for end in await platform.ends("t")) == ["aborted", "terminal"]


async def test_a_run_taken_down_leaves_the_end_a_nested_run_on_its_thread_owes_its_holder(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    question, _chain = await _holding_a_nested_question(platform)

    async def _cut(_routing: ChainedResume, _notice: Any, *, notes: Any) -> Any:
        raise ConnectionError("the worker was lost in the fire")

    with monkeypatch.context() as patched:
        patched.setattr(park_wait, "fire_terminal_chain", _cut)
        platform.stores.script(answer("nested done"))
        with pytest.raises(ConnectionError, match="the worker was lost in the fire"):
            await platform.answer(question, "blue")

    await _cancelled_run_on(platform, "nested")
    platform.stores.script(answer("outer done"))
    await platform.redeliver_resume(question)

    assert await platform.live_steps("t") == []
    assert ("finished", "outer done") in await platform.waiting_outcomes()


async def test_a_resumer_whose_answer_ends_a_held_call_reads_its_end_where_the_holder_goes_on_waiting(
    platform: AskingPlatform,
) -> None:
    """The holder's delivery tool hands the end off: it is in, and the holder ends by a drive of its own."""
    told: list[tuple[str, Any]] = []

    @platform.app.tools.tool(force=True, name="holder_deliver", meta={TOOL_META_PAUSES: True})
    async def holder_deliver(chain_token: str, status: str, result: Any) -> Any:
        """Take the held call's end and leave the holder waiting."""
        told.append((status, result))
        return ResumeHandedOff()

    platform.stores.script(step(ask_call("n1", to="caller")))
    async with a_run_of_another_driver("holder", DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="n", checkpoint_provider=DURABLE, tools=["ask"])
    [question] = await platform.questions()
    platform.stores.script(answer("nested done"))

    outcome = await platform.resume(question, "blue")

    assert (outcome.kind, outcome.result) == ("result", "nested done")
    assert told == [("succeeded", "nested done")]
    assert await platform.live_steps("n") == []
    assert [end.value for end in await platform.ends("n")] == ["nested done"]
    assert not await platform.store.continuation_due_present(platform.redis, question)


async def test_a_resume_cancelled_again_while_its_end_is_recorded_still_records_it(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    question, _chain = await _holding_a_nested_question(platform, "slow", to="caller")
    platform.stores.script(step(tool_call("slow", "n2")))
    settle, recording, released = resume.settled_end, asyncio.Event(), asyncio.Event()

    async def _held_settle(*given: Any) -> Any:
        recording.set()
        await park_until(released)
        return await settle(*given)

    monkeypatch.setattr(resume, "settled_end", _held_settle)
    resuming = asyncio.create_task(platform.resume(question, "blue"))
    await wait_reached(held.running, "the resumed run's tool call")
    resuming.cancel()
    await wait_reached(recording, "the recording of its end")
    for _again in range(2):
        resuming.cancel()
        ended, _ = await asyncio.wait({resuming}, timeout=STAYS_CLEAR_S)
        assert not ended
    released.set()
    with pytest.raises(asyncio.CancelledError):
        await resuming

    [nested_end] = await platform.ends("n")
    assert (nested_end.resolution, nested_end.value) == (
        "aborted",
        RunFailed(outcome={"status": "aborted", "reason": "CancelledError"}),
    )
    assert await platform.live_steps("n") == []
