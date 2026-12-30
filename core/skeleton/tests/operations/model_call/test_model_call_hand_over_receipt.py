"""The turn's hand-over receipt: marked once, by the outermost model call, as its lines and input land in its thread,
and left unmarked by every end before that write."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage
from tai42_contract.conversations import HandOverReceipt, reset_hand_over_receipt, set_hand_over_receipt
from tai42_contract.interactions import CallerAskLanding, SuspendedInteraction, declare_caller_ask_landing
from tai42_contract.tools import tool_call_frame
from tai42_kit.time_testing import wait_reached

from tai42_skeleton.operations.model_call import thread_lease
from tai42_skeleton.operations.model_call.errors import CallerAskRefusedError, ThreadBusyError
from tai42_skeleton.operations.model_call.input import ModelCallArguments
from tai42_skeleton.operations.model_call.operation import run_model_call
from tai42_skeleton.operations.model_call.pause import thread_wait
from tai42_skeleton.operations.model_call.pause.index import pause_index
from tai42_skeleton.tools.binding.errors import UnreachedToolError

from ..._fakes.scripted_chat import answer, call
from ._rig import DURABLE, Rig, RigTool, asking_tool, rig_bound


class _CountedReceipt(HandOverReceipt):
    """A receipt that counts its marks."""

    __slots__ = ("marks",)

    def __init__(self) -> None:
        super().__init__()
        self.marks = 0

    def mark(self) -> None:
        self.marks += 1
        super().mark()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        yield bound


@contextlib.contextmanager
def _turn() -> Iterator[_CountedReceipt]:
    """A turn that deposits its receipt around the call."""
    receipt = _CountedReceipt()
    token = set_hand_over_receipt(receipt)
    try:
        yield receipt
    finally:
        reset_hand_over_receipt(token)


@pytest.mark.parametrize("lines", [[], [{"role": "user", "content": "before"}]], ids=["no lines", "lines"])
async def test_the_receipt_is_marked_once_before_the_first_model_request(rig: Rig, lines: list[Any]) -> None:
    marks_at_request: list[int] = []

    with _turn() as receipt:

        def first(_messages: list[BaseMessage]) -> AIMessage:
            marks_at_request.append(receipt.marks)
            return answer("hello")

        rig.script(first)
        await rig.call(input={"text": "hi", "unseen": lines}, thread="t")

    assert marks_at_request == [1]
    assert receipt.marks == 1


async def test_a_call_that_fails_after_its_write_leaves_the_receipt_marked(rig: Rig) -> None:
    rig.script(RuntimeError("provider down"))
    with _turn() as receipt, pytest.raises(Exception, match="provider down"):
        await rig.call(input={"text": "hi"}, thread="t")
    assert receipt.marked


async def test_a_nested_call_marks_no_receipt(rig: Rig) -> None:
    async def nested(**_arguments: Any) -> Any:
        return await run_model_call(ModelCallArguments.model_validate({"input": {"text": "in"}, "thread": "n"}))

    rig.tools.add(RigTool(name="nested", run=nested))
    rig.script(call("nested"), answer("out"))
    rig.script(answer("inner"))
    with _turn() as receipt:
        assert await rig.call(input={"text": "hi"}, thread="t", tools=["nested"]) == "out"
    assert receipt.marks == 1


async def test_a_refused_call_leaves_the_receipt_unmarked(rig: Rig) -> None:
    rig.tools.add(asking_tool("q1", caller=True))
    rig.script()
    with _turn() as receipt, pytest.raises(UnreachedToolError):
        await rig.call(input={"text": "hi"}, thread="t", tools=["nowhere"])
    assert not receipt.marked
    rig.script()
    with (
        _turn() as receipt,
        declare_caller_ask_landing(CallerAskLanding(can_land=False, label="chat")),
        pytest.raises(CallerAskRefusedError),
    ):
        await rig.call(input={"text": "hi"}, thread="t", tools=["ask"])
    assert not receipt.marked


@pytest.fixture
async def held_thread(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A paused thread ``t`` whose step a drive holds, the platform holding nothing else of its run."""
    rig.tools.add(asking_tool("q1"))
    rig.script(call("ask"))
    with tool_call_frame():
        paused = await rig.call(input={"text": "ask"}, thread="t", checkpoint_provider=DURABLE, tools=["ask"])
    assert isinstance(paused, SuspendedInteraction)

    async def _none_pending(_run: str, *, reason: str, terminal: str) -> bool:
        return False

    async def _none_open(_run: str) -> list[str]:
        return []

    monkeypatch.setattr(thread_wait, "kill_run_if_pending", _none_pending)
    monkeypatch.setattr(thread_wait, "open_run_parks", _none_open)
    entry = await pause_index().read_entry("q1")
    assert entry is not None
    async with pause_index().claim(entry["thread_key"], entry["superstep_id"]) as lease:
        yield lease


async def test_the_waits_refusal_leaves_the_receipt_unmarked(
    rig: Rig, held_thread: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(thread_lease, "interactions_settings", lambda: SimpleNamespace(idle_ttl_seconds=0))
    rig.script()
    with _turn() as receipt, pytest.raises(ThreadBusyError):
        await rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE)
    assert not receipt.marked


async def test_a_stop_inside_the_wait_leaves_the_receipt_unmarked(
    rig: Rig, held_thread: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = asyncio.Event()

    async def _none_open(_run: str) -> list[str]:
        waiting.set()
        return []

    monkeypatch.setattr(thread_wait, "open_run_parks", _none_open)
    rig.script()
    with _turn() as receipt:
        running = asyncio.create_task(rig.call(input={"text": "hi"}, thread="t", checkpoint_provider=DURABLE))
        await wait_reached(waiting, "the wait on the paused thread")
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    assert not receipt.marked
