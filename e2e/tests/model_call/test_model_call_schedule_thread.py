"""A schedule's model call on a ``thread``: remembered from one fire to the next.

Over ``model_call_stack``, a schedule that runs as a named key: its second fire's request holds the first fire's
answer; and where the first fire paused on a question, the second withdraws it and is answered over the withdrawn
result.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from tai42_skeleton.operations.model_call.pause.thread_wait import LATER_CALL_CAUSE

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.seeding import ROOT_KEY_ID
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._model_call_pause_support import ASK, asking
from ._model_call_support import MODEL_CALL_TOOL, holds, sent_messages, slug, text_input, tool_messages

pytestmark = pytest.mark.needs(
    "helper:llm",
    "probe-tools",
    "kind:backend",
    "setting:backend-scheduler-process",
    "setting:extension:schedule_task",
    "setting:checkpoint:redis",
)

# A whole-second schedule interval: a scheduler re-arms on integer seconds.
_INTERVAL_SECONDS = 3


@contextlib.asynccontextmanager
async def _scheduled(api: ApiClient, name: str, arguments: dict[str, Any]) -> AsyncIterator[None]:
    """A schedule of model calls with ``arguments``, gone on exit."""
    await api.post(
        "/api/schedules",
        json={
            "target_kind": "tool",
            "target_name": MODEL_CALL_TOOL,
            "tool_kwargs": arguments,
            "cadence": {"kind": "interval", "every": _INTERVAL_SECONDS},
            "schedule_name": name,
            "runs_as": ROOT_KEY_ID,
        },
    )
    try:
        yield
    finally:
        await api.delete(f"/api/schedules/{name}")


async def _asked_twice(llm_stub: LlmStub) -> None:
    """Return once two fires asked the model."""

    async def asked() -> bool:
        return len(llm_stub.requests) >= 2

    await wait_for_async(asked, deadline=SESSION_DEADLINE, message="the schedule never fired twice")


async def test_a_schedule_s_thread_is_remembered_from_one_fire_to_the_next(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    first_answer = uniq("first fire")
    llm_stub.reset()
    llm_stub.script([{"content": first_answer}, *({"content": "again"} for _ in range(10))])

    arguments = {"input": text_input(uniq("tick")), "thread": uniq("thread")}
    async with _scheduled(model_call_stack.api(), slug(uniq, "mc-remembering"), arguments):
        await _asked_twice(llm_stub)

    assert not holds(sent_messages(llm_stub, 0), first_answer)
    assert holds(sent_messages(llm_stub, 1), first_answer)


async def test_a_schedule_s_second_fire_on_its_paused_thread_withdraws_the_question(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([asking(uniq("question")), *({"content": "answered"} for _ in range(10))])

    arguments = {"input": text_input(uniq("tick")), "tools": [ASK], "thread": uniq("thread")}
    async with _scheduled(model_call_stack.api(), slug(uniq, "mc-paused-schedule"), arguments):
        await _asked_twice(llm_stub)

    assert tool_messages(sent_messages(llm_stub, 1)) == [f"withdrawn: {LATER_CALL_CAUSE}"]
