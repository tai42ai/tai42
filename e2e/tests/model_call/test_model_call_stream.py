"""``POST /api/model-call`` with ``Accept: text/event-stream``: the run's events as they happen, and one frame that
ends the stream.

Over ``model_call_stack`` as the root key: a call with a tool streams ``tool.call`` and ``tool.result`` with the
model's own call id, then ``message.final``, ``usage`` and ``result``, whose data is the JSON form's object; a step
bound ends the stream on ``error`` with its code and text; a refusal of the input is its status, before any frame.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.stack import TaiStack

from ._model_call_support import (
    CALL_TIMEOUT,
    MODEL_CALL_ROUTE,
    SCRIPTED_MODEL,
    STREAM_ACCEPT,
    ended_row,
    streamed,
    text_input,
)

pytestmark = [SCRIPTED_MODEL, pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")]


async def test_a_call_with_a_tool_streams_its_events_in_order_and_ends_on_its_result(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    payload, answer = uniq("payload"), uniq("answer")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_echo", "arguments": {"payload": payload}}}, {"content": answer}])

    frames = await streamed(api, {"input": text_input(uniq("stream it")), "tools": ["e2e_echo"]})

    names = [name for name, _ in frames]
    assert names[-3:] == ["message.final", "usage", "result"], names
    call = next(data for name, data in frames if name == "tool.call")
    result = next(data for name, data in frames if name == "tool.result")
    assert names.index("tool.call") < names.index("tool.result") < names.index("message.final"), names
    assert (call["name"], call["arguments"]) == ("e2e_echo", {"payload": payload})
    assert (result["call_id"], result["name"], result["ok"]) == (call["call_id"], "e2e_echo", True)
    final = dict(frames)["message.final"]
    assert final["text"] == answer
    ended = frames[-1][1]
    assert (ended["answer"], ended["usage"]) == (answer, frames[-2][1])
    row = await ended_row(api, ended["run_id"])
    assert (row["kind"], row["door"]) == ("model-call", "api:model-call")


async def test_a_step_bound_ends_the_stream_on_its_error(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_echo", "arguments": {"payload": uniq("again")}}}])

    frames = await streamed(
        model_call_stack.api(), {"input": text_input(uniq("loop")), "tools": ["e2e_echo"], "max_steps": 1}
    )

    assert frames[-1] == (
        "error",
        {"code": "step_bound", "message": "the model call reached its step bound (1) without an answer"},
    )
    assert "result" not in [name for name, _ in frames]


async def test_a_refusal_of_the_input_is_its_status_before_any_frame(
    model_call_stack: TaiStack, llm_stub: LlmStub
) -> None:
    llm_stub.reset()
    async with model_call_stack.api().post_stream(
        MODEL_CALL_ROUTE, json={"input": {"attachments": []}}, headers=STREAM_ACCEPT, timeout=CALL_TIMEOUT
    ) as response:
        await response.aread()
    assert response.status_code == 400
    assert response.json() == {"error": "empty input"}
    assert llm_stub.requests == []
