"""What the end of a model call's run leaves: no question and no pause of a run that failed, the thread minted for it
marked finished however it ended."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.errors import ErrorKind
from tai42_contract.interactions import RunFailed, RunTerminalFailed, SuspendedInteraction
from tai42_kit.interactions.park_giveup import ParkGiveUpFailure
from tai42_kit.interactions.park_index import ParkIndex

from tai42_skeleton.operations.model_call import prepare
from tai42_skeleton.operations.model_call.errors import UsageMissingError
from tai42_skeleton.operations.model_call.names import pause_thread_key, stored_thread_name
from tai42_skeleton.operations.model_call.pause import drive
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.pause.resume_tool import model_call_giveup_handler

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, Rig, asking_tool, rig_bound


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        monkeypatch.setattr(prepare, "llm_provider_settings", lambda: SimpleNamespace(checkpoint=DURABLE, llm="openai"))
        yield bound


@pytest.fixture
def withdrawn(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The questions withdrawn from the platform, in order."""
    ids: list[str] = []

    async def _withdraw(interaction_id: str) -> str:
        ids.append(interaction_id)
        return "pruned"

    monkeypatch.setattr(drive, "withdraw_left_question", _withdraw)
    return ids


def _asking_without_figures() -> Any:
    return answer(tool_calls=[{"id": "c1", "name": "ask", "args": {}}], usage=None)


async def _paused_on_a_minted_thread(rig: Rig) -> tuple[str, str]:
    """A call with no thread paused on ``q1``; the provider and the stored name of the thread minted for it."""
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    assert isinstance(await rig.call(input={"text": "ask me"}, tools=["ask"]), SuspendedInteraction)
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
    assert await pause_index().live_steps(pause_thread_key(DURABLE, stored_name)) == []
    latest = rig.savers[DURABLE].get_tuple({"configurable": {"thread_id": stored_name}})
    assert latest is not None
    [place] = [m for m in latest.checkpoint["channel_values"]["messages"] if isinstance(m, ToolMessage)]
    assert place.content == f"withdrawn: {drive.LEFT_STEP_CAUSE}"
    late = await resume_model_call("q1", "blue")
    assert late == RunFailed(outcome={"status": "aborted", "reason": drive.LEFT_STEP_CAUSE})


async def test_a_resumed_run_that_asks_again_without_usage_figures_leaves_no_question_and_no_pause(
    rig: Rig, withdrawn: list[str]
) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.tools.add(asking_tool("q2"))
    rig.script(_asking_without_figures())

    with pytest.raises(RunTerminalFailed):
        await resume_model_call("q1", "blue")

    assert withdrawn == ["q2"]
    assert await pause_index().live_steps(pause_thread_key(*minted)) == []
    assert rig.finished == [minted]


async def test_a_minted_thread_is_finished_once_its_resumed_run_answers(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.script(answer("blue it is"))

    assert await resume_model_call("q1", "blue") == "blue it is"

    assert rig.finished == [minted]


async def test_a_minted_thread_is_finished_once_its_resumed_run_fails(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)
    rig.script(RuntimeError("provider down"))

    with pytest.raises(RunTerminalFailed):
        await resume_model_call("q1", "blue")

    assert rig.finished == [minted]


async def test_a_minted_thread_is_not_finished_while_its_resumed_run_pauses_again(rig: Rig) -> None:
    await _paused_on_a_minted_thread(rig)
    rig.tools.add(asking_tool("q2"))
    rig.script(call("ask", "c2"))

    assert isinstance(await resume_model_call("q1", "blue"), SuspendedInteraction)

    assert rig.finished == []


async def test_a_minted_thread_is_finished_once_the_platform_gives_its_run_up(rig: Rig) -> None:
    minted = await _paused_on_a_minted_thread(rig)

    failure = ParkGiveUpFailure(
        outcome={"status": "error"},
        message="never resumed",
        error_type="TimeoutError",
        kind=ErrorKind.TIMED_OUT,
        transport=False,
    )

    given_up = await model_call_giveup_handler("q1", failure)

    assert given_up is not None
    assert given_up.result == RunFailed(outcome={"status": "error"})
    assert rig.finished == [minted]
