"""A call on a thread whose run is paused: the waiting run is ended, out loud, before the call writes anything.

The platform's side of a run's questions — which are pending, the run's take-down and its end — is the rig's stand-in;
the model call's own side — its pause index, its thread and its kill handler — runs as it is.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from tai42_contract.interactions import PARK_COMPLETION_WITHDRAWN, RunFailed, SuspendedInteraction
from tai42_contract.tools import get_run_delivery_id, tool_call_frame

from tai42_skeleton.operations.model_call.input import ModelCallArguments
from tai42_skeleton.operations.model_call.names import pause_thread_key, stored_thread_name
from tai42_skeleton.operations.model_call.operation import run_model_call
from tai42_skeleton.operations.model_call.pause import thread_wait
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.operations.model_call.pause.resume import resume_model_call
from tai42_skeleton.operations.model_call.pause.resume_tool import model_call_kill_handler

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, Rig, RigTool, asking_tool, rig_bound


class RigPlatform:
    """The platform's record of each run's pending questions, and the end a take-down gives the run."""

    def __init__(self) -> None:
        self.pending: dict[str, list[str]] = {}
        self.chains: dict[str, list[str]] = {}
        self.ends: dict[str, str] = {}

    def asked(self, run_delivery_id: str, interaction_id: str, *, chain_keys: Sequence[str] = ()) -> None:
        """A question of the run, asked by a run nested under the calls ``chain_keys`` name, innermost first."""
        self.pending.setdefault(run_delivery_id, []).append(interaction_id)
        self.chains[interaction_id] = list(chain_keys)

    def answered(self, interaction_id: str) -> None:
        for members in self.pending.values():
            if interaction_id in members:
                members.remove(interaction_id)

    async def kill_run_if_pending(self, run_delivery_id: str, *, reason: str, terminal: str) -> bool:
        members = self.pending.pop(run_delivery_id, [])
        if not members:
            return False
        for member in members:
            for node in (member, *self.chains.get(member, ())):
                await model_call_kill_handler(node, reason)
        self.ends[run_delivery_id] = terminal
        return True

    async def open_run_parks(self, run_delivery_id: str) -> list[str]:
        return []


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> RigPlatform:
    platform = RigPlatform()
    monkeypatch.setattr(thread_wait, "kill_run_if_pending", platform.kill_run_if_pending)
    monkeypatch.setattr(thread_wait, "open_run_parks", platform.open_run_parks)
    return platform


async def _paused_call(rig: Rig, platform: RigPlatform, interaction_id: str = "q1") -> SuspendedInteraction:
    """A first call on thread ``t`` that asks and pauses, its question pending on the platform."""
    rig.tools.add(asking_tool(interaction_id))
    rig.script(call("ask", question="colour?"))
    with tool_call_frame():
        paused = await rig.call(input={"text": "ask me"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
        run_delivery_id = get_run_delivery_id()
    assert isinstance(paused, SuspendedInteraction)
    assert run_delivery_id is not None
    platform.asked(run_delivery_id, interaction_id)
    return paused


def _thread_key(thread: str = "t") -> str:
    return pause_thread_key(DURABLE, stored_thread_name("alice", thread))


def _tool_lines(rig: Rig, thread: str = "t") -> list[str]:
    saver = rig.savers[DURABLE]
    latest = saver.get_tuple({"configurable": {"thread_id": stored_thread_name("alice", thread)}})
    assert latest is not None
    messages = latest.checkpoint["channel_values"]["messages"]
    return [str(m.content) for m in messages if isinstance(m, ToolMessage)]


async def test_a_second_call_on_a_paused_thread_withdraws_the_question_and_answers(
    rig: Rig, platform: RigPlatform
) -> None:
    await _paused_call(rig, platform)
    second = rig.script(answer("answered with the whole memory"))

    assert await rig.call(input={"text": "never mind"}, thread="t", checkpoint_provider=DURABLE) == (
        "answered with the whole memory"
    )

    assert await pause_index().live_steps(_thread_key()) == []
    assert list(platform.ends.values()) == [PARK_COMPLETION_WITHDRAWN]
    assert _tool_lines(rig) == [f"withdrawn: {thread_wait.LATER_CALL_CAUSE}"]
    assert [m.type for m in second.sent[0]][-3:] == ["ai", "tool", "human"]

    late = await resume_model_call("q1", "blue")
    assert late == RunFailed(outcome={"status": "aborted", "reason": thread_wait.LATER_CALL_CAUSE})
    assert _tool_lines(rig) == [f"withdrawn: {thread_wait.LATER_CALL_CAUSE}"]


async def test_an_answer_buffered_but_not_yet_driven_is_written_as_the_answer(rig: Rig, platform: RigPlatform) -> None:
    await _paused_call(rig, platform)
    index = pause_index()
    entry = await index.read_entry("q1")
    assert entry is not None
    await index.buffer(entry["thread_key"], entry["superstep_id"], "q1", "blue")
    platform.answered("q1")
    rig.script(answer("your colour is blue"))

    await rig.call(input={"text": "and?"}, thread="t", checkpoint_provider=DURABLE)

    assert await index.live_steps(_thread_key()) == []
    assert _tool_lines(rig) == ["blue"]


async def test_two_questions_of_one_step_are_both_withdrawn(rig: Rig, platform: RigPlatform) -> None:
    rig.tools.add(asking_tool("q1"))
    rig.tools.tools["ask"].run = _asking_in_turn(["q1", "q2"])
    rig.script(answer(tool_calls=[{"id": "c1", "name": "ask", "args": {}}, {"id": "c2", "name": "ask", "args": {}}]))
    with tool_call_frame():
        paused = await rig.call(input={"text": "two"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
        run_delivery_id = get_run_delivery_id()
    assert isinstance(paused, SuspendedInteraction)
    assert run_delivery_id is not None
    platform.asked(run_delivery_id, "q1")
    platform.asked(run_delivery_id, "q2")
    rig.script(answer("fine"))

    await rig.call(input={"text": "skip both"}, thread="t", checkpoint_provider=DURABLE)

    withdrawn = f"withdrawn: {thread_wait.LATER_CALL_CAUSE}"
    assert _tool_lines(rig) == [withdrawn, withdrawn]


async def test_a_pause_on_another_provider_is_another_thread(rig: Rig, platform: RigPlatform) -> None:
    await _paused_call(rig, platform)
    rig.script(answer("elsewhere"))

    assert await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider="memory") == "elsewhere"

    assert await pause_index().live_steps(_thread_key()) != []
    assert platform.ends == {}


async def test_a_step_the_platform_no_longer_holds_is_ended_by_the_later_call(rig: Rig, platform: RigPlatform) -> None:
    await _paused_call(rig, platform)
    platform.pending.clear()
    rig.script(answer("went on"))

    await rig.call(input={"text": "again"}, thread="t", checkpoint_provider=DURABLE)

    assert await pause_index().live_steps(_thread_key()) == []
    assert _tool_lines(rig) == [f"withdrawn: {thread_wait.UNHELD_STEP_CAUSE}"]


async def test_a_call_on_a_thread_paused_through_a_nested_model_call_withdraws_the_nested_question(
    rig: Rig, platform: RigPlatform
) -> None:
    rig.tools.add(asking_tool("q1"))

    async def nested_call(**_arguments: Any) -> Any:
        return await run_model_call(
            ModelCallArguments.model_validate(
                {"input": {"text": "ask"}, "thread": "n", "checkpoint_provider": DURABLE, "tools": ["ask"]}
            )
        )

    rig.tools.add(RigTool(name="nested", run=nested_call, pauses=True))
    rig.script(call("nested"))
    rig.script(call("ask", question="colour?"))
    with tool_call_frame():
        paused = await rig.call(input={"text": "go"}, thread="t", checkpoint_provider=DURABLE, tools=["nested"])
        run_delivery_id = get_run_delivery_id()
    assert isinstance(paused, SuspendedInteraction)
    assert run_delivery_id is not None
    [step] = await pause_index().live_steps(_thread_key())
    barrier = await pause_index().read_barrier(_thread_key(), step)
    assert barrier is not None
    [chain_key] = barrier.expected
    assert chain_key != "q1"
    platform.asked(run_delivery_id, "q1", chain_keys=[chain_key])
    second = rig.script(answer("went on without it"))

    assert await rig.call(input={"text": "never mind"}, thread="t", checkpoint_provider=DURABLE) == (
        "went on without it"
    )

    withdrawn = f"withdrawn: {thread_wait.LATER_CALL_CAUSE}"
    assert await pause_index().live_steps(_thread_key()) == []
    assert await pause_index().live_steps(_thread_key("n")) == []
    assert _tool_lines(rig) == [withdrawn]
    assert _tool_lines(rig, "n") == [withdrawn]
    assert [m.type for m in second.sent[0]][-3:] == ["ai", "tool", "human"]
    assert second.sent[0][-2].content == withdrawn


def _asking_in_turn(interaction_ids: list[str]) -> Any:
    remaining = list(interaction_ids)

    def ask(**_arguments: Any) -> SuspendedInteraction:
        return asking_tool(remaining.pop(0)).run()

    return ask
