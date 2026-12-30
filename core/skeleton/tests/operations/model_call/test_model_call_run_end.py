"""What the end of a model call's run leaves: no question and no pause of a run that failed, the thread minted for it
marked finished however it ended."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import (
    RunFailed,
    SuspendedInteraction,
    reset_drive_redelivery,
    set_drive_redelivery,
)
from tai42_kit.interactions.park_drivers import ParkGiveUpFailure
from tai42_kit.interactions.park_index import ParkIndex
from tai42_kit.interactions.park_wait import give_up
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.operations.model_call import prepare, thread_store
from tai42_skeleton.operations.model_call.errors import ProviderRefusalError, UsageMissingError
from tai42_skeleton.operations.model_call.names import stored_thread_name, thread_key
from tai42_skeleton.operations.model_call.pause import takedown
from tai42_skeleton.operations.model_call.pause.errors import PauseBarrierNotFoundError
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, HeldTool, Rig, RigTool, asking_tool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        monkeypatch.setattr(prepare, "llm_provider_settings", lambda: SimpleNamespace(checkpoint=DURABLE))
        yield bound


@pytest.fixture
def withdrawn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The questions withdrawn from the platform, in order."""
    ids: list[str] = []

    async def _withdraw(interaction_id: str) -> str:
        ids.append(interaction_id)
        return "pruned"

    monkeypatch.setattr(takedown, "withdraw_left_question", _withdraw)
    return ids


def _asking_without_figures() -> Any:
    return answer(tool_calls=[{"id": "c1", "name": "ask", "args": {}}], usage=None)


async def _paused_on_a_minted_thread(rig: Rig, *tools: str) -> tuple[str, str]:
    """A call with no thread paused on ``q1``; the provider and the stored name of the thread minted for it."""
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    assert isinstance(await rig.call(input={"text": "ask me"}, tools=["ask", *tools]), SuspendedInteraction)
    assert rig.finished == []
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    return entry["provider"], entry["stored_name"]


async def test_a_pausing_step_without_usage_figures_leaves_no_question_and_no_pause(
    rig: Rig, withdrawn: list[str]
) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(_asking_without_figures())

    with pytest.raises(UsageMissingError):
        await rig.call(input={"text": "ask me"}, tools=["ask"])

    assert withdrawn == ["q1"]
    assert await pause_index().read_entry("q1") is None
    assert len(rig.finished) == 1


@pytest.mark.parametrize("failure", [asyncio.CancelledError, ConnectionError])
async def test_a_call_that_ends_as_its_pause_is_indexed_leaves_no_question_and_no_pause(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, withdrawn: list[str], failure: type[BaseException]
) -> None:
    persist = ParkIndex.persist

    async def _ended_once_written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        raise failure

    monkeypatch.setattr(ParkIndex, "persist", _ended_once_written)
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))

    with pytest.raises(failure):
        await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    stored_name = stored_thread_name("alice", "t")
    assert withdrawn == ["q1"]
    assert await pause_index().live_steps(thread_key(DURABLE, stored_name)) == []
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_name}})
    assert latest is not None
    [place] = [m for m in latest.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)]
    assert place.content == f"withdrawn: {takedown.LEFT_STEP_CAUSE}"
    late = await resume_model_call("q1", "blue")
    assert late == RunFailed(outcome={"status": "aborted", "reason": takedown.LEFT_STEP_CAUSE})


async def test_a_resumed_run_that_asks_again_without_usage_figures_leaves_no_question_and_no_pause(
    rig: Rig, withdrawn: list[str]
) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.tools.add(asking_tool("q2"))
    rig.script(_asking_without_figures())

    assert isinstance(await resume_model_call("q1", "blue"), RunFailed)

    assert withdrawn == ["q2"]
    assert await pause_index().live_steps(thread_key(*minted)) == []
    assert rig.finished == [minted]


async def test_a_resumed_run_that_is_cancelled_after_it_asked_leaves_no_question_and_its_end_recorded(
    rig: Rig, withdrawn: list[str]
) -> None:
    held = HeldTool()
    rig.tools.add(held.tool)
    minted = await _paused_on_a_minted_thread(rig, "slow")
    asked = asyncio.Event()
    second = asking_tool("q2")

    def ask(**arguments: Any) -> SuspendedInteraction:
        try:
            return second.run(**arguments)
        finally:
            asked.set()

    rig.tools.add(replace(second, run=ask))
    asking = {"id": "c2", "name": "ask", "args": {}}
    rig.script(answer(tool_calls=[asking, {"id": "c3", "name": "slow", "args": {}}]))
    redelivery = set_drive_redelivery(False)
    try:
        resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    finally:
        reset_drive_redelivery(redelivery)
    await wait_reached(held.running, "the resumed run's slow tool")
    await wait_reached(asked, "the resumed run's question")
    resumed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resumed

    assert withdrawn == ["q2"]
    assert await pause_index().live_steps(thread_key(*minted)) == []
    assert await resume_model_call("q1", "blue") == RunFailed(outcome={"status": "aborted", "reason": "CancelledError"})
    assert rig.finished == [minted]


async def _written_then(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, then: Callable[[], Awaitable[None]]
) -> tuple[str, str]:
    """A resumed run on a minted thread, about to pause again on ``q2``: ``then`` follows the write of that pause."""
    minted = await _paused_on_a_minted_thread(rig)
    persist = ParkIndex.persist

    async def _written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        await then()

    monkeypatch.setattr(ParkIndex, "persist", _written)
    rig.tools.add(asking_tool("q2"))
    rig.script(call("ask", "c2"))
    return minted


async def _stands_on_its_new_pause(rig: Rig, minted: tuple[str, str], withdrawn: list[str]) -> None:
    """The answer delivered again reads the pause that was written, whose question is asked still and ends the run."""
    assert withdrawn == []
    assert rig.finished == []
    assert len(await pause_index().live_steps(thread_key(*minted))) == 1
    paused = await resume_model_call("q1", "blue")
    assert isinstance(paused, SuspendedInteraction)
    assert paused.interaction_ids == ["q2"]
    rig.script(answer("done"))
    assert await resume_model_call("q2", "red") == "done"


async def test_a_resumed_run_whose_next_pause_is_written_and_then_lost_stands_on_that_pause(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, withdrawn: list[str]
) -> None:
    async def _lost() -> None:
        raise ConnectionError("the pause index is out of reach")

    minted = await _written_then(monkeypatch, rig, _lost)
    with pytest.raises(ConnectionError, match="the pause index is out of reach"):
        await resume_model_call("q1", "blue")

    await _stands_on_its_new_pause(rig, minted, withdrawn)


async def test_a_resumed_run_cancelled_as_its_next_pause_is_written_stands_on_that_pause(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, withdrawn: list[str]
) -> None:
    written = asyncio.Event()

    async def _held() -> None:
        written.set()
        await asyncio.Event().wait()

    minted = await _written_then(monkeypatch, rig, _held)
    resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(written, "the write of the next pause")
    resumed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await resumed

    await _stands_on_its_new_pause(rig, minted, withdrawn)


@dataclass
class _HeldWithdrawal:
    """A withdrawal that waits until released, and the questions it then withdrew."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    withdrawn: list[str] = field(default_factory=list)

    async def withdraw(self, interaction_id: str) -> str:
        self.reached.set()
        await park_until(self.released)
        self.withdrawn.append(interaction_id)
        return "pruned"


@pytest.fixture
def withdrawal(monkeypatch: pytest.MonkeyPatch) -> _HeldWithdrawal:
    held = _HeldWithdrawal()
    monkeypatch.setattr(takedown, "withdraw_left_question", held.withdraw)
    return held


async def test_a_call_cancelled_while_its_question_is_withdrawn_still_withdraws_it(
    rig: Rig, withdrawal: _HeldWithdrawal
) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(_asking_without_figures())
    running = asyncio.create_task(rig.call(input={"text": "ask me"}, tools=["ask"]))
    await wait_reached(withdrawal.reached, "the withdrawal")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    withdrawal.released.set()

    async def withdrawn() -> bool:
        return withdrawal.withdrawn == ["q1"]

    await poll_until(withdrawn)


async def test_a_resumed_run_whose_question_cannot_be_withdrawn_has_its_end_recorded(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    await _paused_on_a_minted_thread(rig)

    async def _down(_interaction_id: str) -> str:
        raise ConnectionError("questions down")

    monkeypatch.setattr(takedown, "withdraw_left_question", _down)
    rig.tools.add(asking_tool("q2"))
    rig.script(_asking_without_figures())

    end = await resume_model_call("q1", "blue")
    assert isinstance(end, RunFailed)
    assert end.outcome["error_type"] == "UsageMissingError"
    assert await resume_model_call("q1", "blue") == end
    assert "question q2 its drive stored and did not pause on could not be withdrawn" in caplog.text


async def test_a_resumed_run_cancelled_while_its_question_is_withdrawn_has_its_end_recorded_and_still_withdraws_it(
    rig: Rig, withdrawal: _HeldWithdrawal
) -> None:
    await _paused_on_a_minted_thread(rig)
    rig.tools.add(asking_tool("q2"))
    rig.script(_asking_without_figures())
    resumed = asyncio.create_task(resume_model_call("q1", "blue"))
    await wait_reached(withdrawal.reached, "the withdrawal")
    resumed.cancel()
    await asyncio.sleep(0)
    withdrawal.released.set()
    with pytest.raises(asyncio.CancelledError):
        await resumed

    async def withdrawn() -> bool:
        return withdrawal.withdrawn == ["q2"]

    await poll_until(withdrawn)
    end = await resume_model_call("q1", "blue")
    assert isinstance(end, RunFailed)
    assert end.outcome["error_type"] == "UsageMissingError"


async def test_a_minted_thread_is_finished_once_its_resumed_run_answers(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.script(answer("blue it is"))

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert rig.finished == [minted]


async def test_a_minted_thread_is_finished_once_its_resumed_run_fails(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.script(RuntimeError("provider down"))

    assert isinstance(await resume_model_call("q1", "blue"), RunFailed)

    assert rig.finished == [minted]


async def test_a_minted_thread_is_not_finished_while_its_resumed_run_pauses_again(rig: Rig) -> None:
    await _paused_on_a_minted_thread(rig)
    rig.tools.add(asking_tool("q2"))
    rig.script(call("ask", "c2"))

    assert isinstance(await resume_model_call("q1", "blue"), SuspendedInteraction)

    assert rig.finished == []


@pytest.fixture
def mark_fails(monkeypatch: pytest.MonkeyPatch, rig: Rig) -> None:
    async def _down(names: list[str], *, retention: Any, provider: str) -> None:
        raise ConnectionError("ledger down")

    monkeypatch.setattr(thread_store, "mark_threads_finished", _down)


@pytest.mark.usefixtures("mark_fails")
async def test_an_answer_stands_where_its_minted_thread_cannot_be_marked(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(answer("no need to ask"))

    assert await rig.call(input={"text": "ask me"}, tools=["ask"]) == "no need to ask"

    assert "could not be marked finished" in caplog.text
    assert "ledger down" in caplog.text


@pytest.mark.usefixtures("mark_fails")
async def test_a_refusal_stands_where_its_minted_thread_cannot_be_marked(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.script(RuntimeError("quota spent"))

    with pytest.raises(ProviderRefusalError, match="quota spent"):
        await rig.call(input={"text": "ask me"}, tools=["ask"])

    assert "could not be marked finished" in caplog.text


@pytest.mark.usefixtures("mark_fails")
async def test_a_cancel_stands_where_its_minted_thread_cannot_be_marked(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    asking = asyncio.Event()

    async def _asks() -> None:
        asking.set()
        await asyncio.Event().wait()

    rig.tools.add(RigTool(name="ask", run=_asks, pauses=True))
    rig.script(call("ask"))
    running = asyncio.create_task(rig.call(input={"text": "ask me"}, tools=["ask"]))
    await wait_reached(asking, "the tool")
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running

    assert "could not be marked finished" in caplog.text


@pytest.mark.usefixtures("mark_fails")
async def test_a_resumed_answer_stands_where_its_minted_thread_cannot_be_marked(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    await _paused_on_a_minted_thread(rig)
    rig.script(answer("blue it is"))

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert "could not be marked finished" in caplog.text


async def test_a_cancel_while_the_minted_thread_is_marked_ends_the_call(
    monkeypatch: pytest.MonkeyPatch, rig: Rig
) -> None:
    marking = asyncio.Event()

    async def _held(names: list[str], *, retention: Any, provider: str) -> None:
        marking.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(thread_store, "mark_threads_finished", _held)
    rig.tools.add(asking_tool("q1"))
    rig.script(answer("no need to ask"))
    running = asyncio.create_task(rig.call(input={"text": "ask me"}, tools=["ask"]))
    await wait_reached(marking, "the mark")
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running


async def test_a_question_that_cannot_be_withdrawn_leaves_the_calls_own_end(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    tried: list[str] = []

    async def _down(interaction_id: str) -> str:
        tried.append(interaction_id)
        raise ConnectionError("questions down")

    monkeypatch.setattr(takedown, "withdraw_left_question", _down)
    rig.tools.add(asking_tool("q1"))
    rig.tools.add(replace(asking_tool("q2"), name="ask_again"))
    rig.script(
        answer(
            tool_calls=[{"id": "c1", "name": "ask", "args": {}}, {"id": "c2", "name": "ask_again", "args": {}}],
            usage=None,
        )
    )

    with pytest.raises(UsageMissingError):
        await rig.call(input={"text": "ask me"}, tools=["ask", "ask_again"])

    assert sorted(tried) == ["q1", "q2"]
    for question in tried:
        assert f"question {question} its drive stored and did not pause on could not be withdrawn" in caplog.text
    assert "questions down" in caplog.text


@pytest.mark.usefixtures("withdrawn")
@pytest.mark.parametrize("failure", [asyncio.CancelledError, ValueError])
async def test_a_step_that_cannot_be_ended_leaves_the_calls_own_end(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, caplog: pytest.LogCaptureFixture, failure: type[BaseException]
) -> None:
    persist = ParkIndex.persist

    async def _ended_once_written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        raise failure

    async def _down(*_arguments: Any, **_fields: Any) -> None:
        raise ConnectionError("index down")

    monkeypatch.setattr(ParkIndex, "persist", _ended_once_written)
    monkeypatch.setattr(takedown, "abort_step", _down)
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))

    with pytest.raises(failure):
        await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    assert "its drive indexed and left could not be ended" in caplog.text
    assert "index down" in caplog.text


@pytest.mark.usefixtures("withdrawn")
async def test_a_step_its_lease_holder_ends_is_left_to_it_without_an_error(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    persist = ParkIndex.persist

    async def _held_once_written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        await self.claim(step["thread_id"], step["step"]).acquire()
        raise ValueError("ended once written")

    monkeypatch.setattr(ParkIndex, "persist", _held_once_written)
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))

    with pytest.raises(ValueError, match="ended once written"):
        await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    assert len(await pause_index().live_steps(thread_key(DURABLE, stored_thread_name("alice", "t")))) == 1
    assert "could not be ended" not in caplog.text


@pytest.mark.usefixtures("withdrawn")
async def test_a_step_ended_between_its_read_and_its_claim_is_passed_over_without_an_error(
    monkeypatch: pytest.MonkeyPatch, rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    persist = ParkIndex.persist

    async def _ended_once_written(self: ParkIndex, **step: Any) -> None:
        await persist(self, **step)
        raise ValueError("ended once written")

    async def _gone(lease: Any, *_arguments: Any, **_fields: Any) -> None:
        raise PauseBarrierNotFoundError(lease.thread_id, lease.step)

    monkeypatch.setattr(ParkIndex, "persist", _ended_once_written)
    monkeypatch.setattr(takedown, "abort_step", _gone)
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))

    with pytest.raises(ValueError, match="ended once written"):
        await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])

    assert "could not be ended" not in caplog.text


async def test_a_minted_thread_is_finished_once_the_platform_gives_its_run_up(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)

    failure = ParkGiveUpFailure(
        outcome={"status": "error"},
        message="never resumed",
        error_type="TimeoutError",
        kind=ErrorKind.TIMED_OUT,
        transport=False,
        answer_abandoned=True,
    )

    given_up = await give_up("q1", failure)

    assert given_up == RunFailed(outcome={"status": "error"})
    assert rig.finished == [minted]
