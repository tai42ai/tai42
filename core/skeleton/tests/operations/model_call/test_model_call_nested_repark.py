"""A run nested in a paused model call that asks again: the model call is told the later deadline, stays paused past it
and names it, with that run's open question, to a resumer that leaves the call waiting on that run."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.interactions import ResumeBuffered, SuspendedInteraction, declare_caller_ask_landing
from tai42_kit.interactions.park_adoption import is_chained_park_key
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.interactions import continuation_dispatch
from tai42_skeleton.operations import interactions as interaction_ops
from tai42_skeleton.operations.model_call import thread_store
from tai42_skeleton.operations.model_call.names import MODEL_CALL_RESUME_TOOL, stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import drive, persist
from tai42_skeleton.operations.model_call.pause.driver import MODEL_CALL_DRIVER
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import answer
from ._another_driver import DOOR_LANDS, a_run_of_another_driver, questions_of
from ._asking_platform import AskingPlatform, ask_call, asking_platform, step, subject_context, tool_call
from ._rig import DURABLE, HeldTool

pytestmark = pytest.mark.usefixtures("preset_use_admitted", "access_control_off")

#: Past the life every entry of the pause index has whatever its deadline, so only a moved deadline keeps it longer.
_LATER = timedelta(days=45)


@pytest.fixture
async def platform(monkeypatch: pytest.MonkeyPatch, fake_redis: Any) -> AsyncIterator[AskingPlatform]:
    """The platform, its model calls and their threads' store serving a wait of 90 days, and the saved call ``nested``
    that asks."""
    settings, longest = SimpleNamespace(chained_park_horizon_cap_hours=24 * 90), datetime.now(UTC) + timedelta(days=90)
    monkeypatch.setattr(persist, "model_call_settings", lambda: settings)
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: longest)
    async with asking_platform(monkeypatch, fake_redis) as started:
        await started.saved_call("nested", tools=["ask"], thread="n", checkpoint_provider=DURABLE)
        yield started


async def _waited_on(thread: str) -> tuple[str, str]:
    """The paused step of ``alice``'s thread ``thread`` and the one entry it waits on."""
    index = pause_index()
    key = thread_key(DURABLE, stored_thread_name("alice", thread))
    [live] = await index.live_steps(key)
    barrier = await index.read_barrier(key, live)
    assert barrier is not None
    [member] = barrier.expected
    return live, member


async def _held_for(platform: AskingPlatform, thread: str) -> float:
    """The seconds the pause index still holds the one entry of ``alice``'s thread ``thread``."""
    index = pause_index()
    key = thread_key(DURABLE, stored_thread_name("alice", thread))
    live, member = await _waited_on(thread)
    held = platform.stores.redis
    return min(await held.ttl(index.entry_key(member)), await held.ttl(index.barrier_key(key, live)))


async def _paused(platform: AskingPlatform, held: str = "nested") -> str:
    """A call on thread ``t`` paused on the nested run's first question; the question."""
    platform.stores.script(step(tool_call("nested", input={"text": "ask them"})))
    platform.stores.script(step(ask_call("n1")))
    paused = await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=[held])
    assert isinstance(paused, SuspendedInteraction)
    assert is_chained_park_key(paused.interaction_id)
    [question] = await platform.questions()
    return question


async def test_a_nested_run_that_asks_again_moves_the_call_it_is_nested_in_out_to_its_later_deadline(
    platform: AskingPlatform,
) -> None:
    question = await _paused(platform)
    assert await _held_for(platform, "t") < _LATER.total_seconds()
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    await platform.answer(question, "blue")

    assert await _held_for(platform, "t") >= _LATER.total_seconds()
    assert platform.tool_lines("n")[0] == '{"answer": "blue", "reply_to": null, "params": null}'
    [_first, second] = await platform.questions()
    platform.stores.script(answer("nested done"))
    platform.stores.script(answer("went on"))
    await platform.answer(second, "green")
    assert platform.tool_lines("t") == ["nested done"]
    assert await platform.waiting_outcomes() == [("finished", "went on")]


async def test_the_later_deadline_reaches_every_call_the_nested_run_is_held_under(platform: AskingPlatform) -> None:
    await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go on"})))
    question = await _paused(platform, "middle")
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    await platform.answer(question, "blue")

    assert await _held_for(platform, "m") >= _LATER.total_seconds()
    assert await _held_for(platform, "t") >= _LATER.total_seconds()


def _kept(platform: AskingPlatform) -> dict[str, datetime]:
    """Until when each of ``alice``'s threads was last kept, by its stored name."""
    assert {provider for provider, _name, _until in platform.stores.kept} <= {DURABLE}
    return {name: until for _provider, name, until in platform.stores.kept}


async def test_the_later_deadline_keeps_the_thread_of_every_call_that_waits_on_it(platform: AskingPlatform) -> None:
    await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go on"})))
    question = await _paused(platform, "middle")
    assert _kept(platform) == {}
    later = datetime.now(UTC) + _LATER
    platform.stores.script(step(ask_call("n2", expiry_at=later)))

    await platform.answer(question, "blue")

    answerable = later + timedelta(seconds=platform.app.interactions.redelivery_horizon_seconds())
    assert _kept(platform) == {
        stored_thread_name("alice", "m"): answerable,
        stored_thread_name("alice", "t"): answerable,
    }


async def test_a_later_deadline_past_what_the_store_served_at_the_first_pause_reaches_every_call_uncut(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    served = {"until": datetime.now(UTC) + _LATER - timedelta(days=10)}
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: served["until"])
    await platform.saved_call("middle", tools=["nested"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go on"})))
    question = await _paused(platform, "middle")
    served["until"] += timedelta(days=20)
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    await platform.answer(question, "blue")

    assert await _held_for(platform, "m") >= _LATER.total_seconds()
    assert await _held_for(platform, "t") >= _LATER.total_seconds()


async def test_a_waiting_calls_deadline_grows_no_further_than_what_its_store_serves_now(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _paused(platform)
    serves = datetime.now(UTC) + _LATER
    monkeypatch.setattr(thread_store, "latest_park_deadline", lambda _provider, _retention: serves)
    _step, waited_on = await _waited_on("t")
    entry = await pause_index().read_entry(waited_on)
    assert isinstance(entry, dict)

    assert MODEL_CALL_DRIVER.horizon_bound(entry) == serves


async def test_a_pause_whose_waiting_calls_thread_could_not_be_kept_is_grown_again_by_the_next_delivery(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _down(name: str, **_given: Any) -> None:
        raise ConnectionError(f"the store of {name} is down")

    question = await _paused(platform)
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))

    with monkeypatch.context() as patched:
        patched.setattr(thread_store, "keep_checkpoint_thread", _down)
        with pytest.raises(ConnectionError, match=stored_thread_name("alice", "t")):
            await platform.answer(question, "blue")
    [_first, second] = await platform.questions()
    assert await platform.standing() == [second]
    assert await platform.store.continuation_due_present(platform.redis, question)
    assert _kept(platform) == {}

    await platform.redeliver_resume(question)

    assert await _held_for(platform, "t") >= _LATER.total_seconds()
    assert set(_kept(platform)) == {stored_thread_name("alice", "t")}
    assert not await platform.store.continuation_due_present(platform.redis, question)
    assert await platform.waiting_outcomes() == []


async def test_a_nested_run_that_asks_for_the_first_time_grows_no_waiter(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []
    grow = drive.grow_waiters

    async def _grown(*given: Any) -> None:
        told.append(given)
        await grow(*given)

    monkeypatch.setattr(drive, "grow_waiters", _grown)
    question = await _paused(platform)
    assert told == []
    platform.stores.script(step(ask_call("n2")))
    await platform.answer(question, "blue")
    assert len(told) == 1


@pytest.mark.parametrize("asks_again", [False, True], ids=["first-question", "asked-again"])
async def test_a_resumer_that_leaves_the_call_waiting_on_the_nested_run_is_told_its_question_and_deadline(
    platform: AskingPlatform, asks_again: bool
) -> None:
    first, later = datetime.now(UTC) + timedelta(hours=2), datetime.now(UTC) + _LATER
    platform.stores.script(step(tool_call("nested", input={"text": "ask them"}), ask_call("c2", to="caller")))
    platform.stores.script(step(ask_call("n1", expiry_at=first)))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"])
    callers, behind = await questions_of(platform, "c2?", "n1?")
    if asks_again:
        platform.stores.script(step(ask_call("n2", expiry_at=later)))
        await platform.answer(behind, "blue")
        [behind] = await questions_of(platform, "n2?")

    outcome = await platform.resume(callers, "round")

    assert outcome.kind == "parked"
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_id == behind
    assert outcome.suspended.interaction_ids == [behind]
    assert outcome.suspended.expiry_at == (later if asks_again else first)
    assert outcome.suspended.resume_owner == MODEL_CALL_RESUME_TOOL


async def test_a_resumer_is_told_the_call_waits_with_nothing_to_answer_while_the_run_it_waits_on_is_driven(
    platform: AskingPlatform,
) -> None:
    """No question stands open behind the nested run, so its deadline is known from the call alone."""
    deadline, held = datetime.now(UTC) + timedelta(hours=2), HeldTool()
    platform.app.tools.tool(force=True, name="slow")(held.tool.run)
    await platform.saved_call("busy", tools=["ask", "slow"], thread="b", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("busy", input={"text": "ask them"}), ask_call("c2", to="caller")))
    platform.stores.script(step(ask_call("n1", expiry_at=deadline)))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["busy", "ask"])
    callers, behind = await questions_of(platform, "c2?", "n1?")
    platform.stores.script(step(tool_call("slow")), answer("nested done"))
    platform.stores.script(answer("went on"))
    answering = asyncio.create_task(platform.answer(behind, "blue"))
    await wait_reached(held.running, "the nested run's tool")

    outcome = await platform.resume(callers, "round")

    held.released.set()
    await answering
    assert outcome.kind == "parked"
    assert outcome.suspended == ResumeBuffered(resume_owner=MODEL_CALL_RESUME_TOOL, expiry_at=deadline)


async def test_a_resumer_is_asked_the_callers_question_of_the_run_the_call_waits_on(platform: AskingPlatform) -> None:
    platform.stores.script(step(tool_call("nested", input={"text": "ask them"}), ask_call("c2", to="caller")))
    platform.stores.script(step(ask_call("n1", to="caller")))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"])
    callers, behind = await questions_of(platform, "c2?", "n1?")

    async with a_run_of_another_driver():
        outcome = await platform.resume(callers, "round")

    assert outcome.kind == "asks"
    assert [asked.id for asked in outcome.asks] == [behind]
    assert isinstance(outcome.suspended, SuspendedInteraction)
    assert outcome.suspended.interaction_ids == outcome.suspended.caller_interaction_ids == [behind]
    assert outcome.suspended.resume_owner == MODEL_CALL_RESUME_TOOL


async def test_an_answer_that_leaves_a_call_waiting_names_its_own_open_question_and_those_behind_a_nested_run(
    platform: AskingPlatform,
) -> None:
    soon, later = datetime.now(UTC) + timedelta(hours=1), datetime.now(UTC) + timedelta(hours=5)
    platform.stores.script(
        step(
            tool_call("nested", input={"text": "ask them"}), ask_call("c2", to="caller"), ask_call("c3", expiry_at=soon)
        )
    )
    platform.stores.script(step(ask_call("n1", expiry_at=later), ask_call("n2", expiry_at=soon)))
    with declare_caller_ask_landing(DOOR_LANDS):
        await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested", "ask"])
    callers, own, *behind = await questions_of(platform, "c2?", "c3?", "n1?", "n2?")

    waiting = await resume_model_call(callers, "round")

    assert waiting == ResumeBuffered(remaining_ids=[own, *behind], resume_owner=MODEL_CALL_RESUME_TOOL, expiry_at=later)


async def _answered_beside(question: str) -> None:
    """Answer ``question`` and let the resume it fires end, while another resume runs."""
    running = set(continuation_dispatch._CONTINUATION_TASKS)
    with subject_context():
        await interaction_ops.answer_interaction(question, "blue")
    await asyncio.gather(*(continuation_dispatch._CONTINUATION_TASKS - running))


async def test_a_deadline_moved_while_a_resumed_call_pauses_again_reaches_the_call_it_is_nested_in(
    platform: AskingPlatform, monkeypatch: pytest.MonkeyPatch
) -> None:
    await platform.saved_call("middle", tools=["nested", "ask"], thread="m", checkpoint_provider=DURABLE)
    platform.stores.script(step(tool_call("middle", input={"text": "go on"})))
    platform.stores.script(step(ask_call("m1")))
    await platform.run(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["middle"])
    [first] = await questions_of(platform, "m1?")
    platform.stores.script(step(tool_call("nested", "m2", input={"text": "ask them"})))
    platform.stores.script(step(ask_call("n1")))
    platform.stores.script(step(ask_call("n2", expiry_at=datetime.now(UTC) + _LATER)))
    write, outside = drive.persist_pause, contextvars.copy_context()

    async def _asked_again_first(identity: persist.PauseIdentity, *given: Any, **named: Any) -> None:
        if identity.thread_key == thread_key(DURABLE, stored_thread_name("alice", "m")):
            monkeypatch.setattr(drive, "persist_pause", write)
            [question] = await questions_of(platform, "n1?")
            await asyncio.create_task(_answered_beside(question), context=outside)
        await write(identity, *given, **named)

    monkeypatch.setattr(drive, "persist_pause", _asked_again_first)

    await platform.answer(first, "go")

    assert await _held_for(platform, "m") >= _LATER.total_seconds()
    assert await _held_for(platform, "t") >= _LATER.total_seconds()
