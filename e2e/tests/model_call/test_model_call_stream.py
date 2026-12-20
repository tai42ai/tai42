"""``POST /api/model-call`` with ``Accept: text/event-stream``: the run's events as they happen, and one frame that
ends the stream.

Over ``model_call_stack`` as the root key: a call with a tool streams ``tool.call`` and ``tool.result`` with the
model's own call id, then ``message.final``, ``usage`` and ``result``, whose data is the JSON form's object; a step
bound ends the stream on ``error`` with its code and text; a refusal of the input is its status, before any frame;
a model that streams thinking on the Messages wire streams ``reasoning.delta``; the structured rail's call is in no
frame. A client that leaves the stream inside a tool call ends the run, its row ``aborted`` and no model request
after it; one that leaves once the run has paused leaves it ``parked`` and its question answerable; a client that
leaves the JSON form leaves the run to its end.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_deadline import SESSION_DEADLINE
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

from ._model_call_support import (
    CALL_TIMEOUT,
    MODEL_CALL_ROUTE,
    STREAM_ACCEPT,
    TOOL_TIER_MODEL,
    called,
    ended_row,
    left_at,
    new_ended_row,
    seen_runs,
    streamed,
    text_input,
)

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")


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


async def test_a_model_that_streams_thinking_streams_reasoning_delta(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    thinking, answer = uniq("thinking it over"), uniq("answer")
    llm_stub.reset()
    llm_stub.script([{"thinking": thinking, "content": answer}])

    frames = await streamed(
        model_call_stack.api(),
        {
            "input": text_input(uniq("think")),
            "llm_provider": "anthropic",
            "llm_kwargs": {"base_url": llm_stub.root_url, "model": "claude-sonnet-4-5"},
        },
    )

    reasoning = "".join(data["text"] for name, data in frames if name == "reasoning.delta")
    assert reasoning == thinking, frames
    assert frames[-1][1]["answer"] == answer


async def test_the_structured_rail_s_call_is_in_no_frame(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    schema = {"title": "Place", "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "Place", "arguments": {"city": "Lisbon"}}}])

    frames = await streamed(
        model_call_stack.api(),
        {"input": text_input(uniq("where")), "response_format": schema, "llm_kwargs": TOOL_TIER_MODEL},
    )

    assert [tool["function"]["name"] for tool in llm_stub.requests[-1]["tools"]] == ["Place"]
    assert [name for name, _ in frames if name in ("tool.call", "tool.result")] == []
    assert frames[-1][1]["answer"] == {"city": "Lisbon"}


async def test_a_client_that_leaves_the_stream_inside_a_tool_call_ends_the_run(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_sleep", "arguments": {"seconds": 5}}}, {"content": "never asked"}])

    await left_at(api, {"input": text_input(uniq("sleep")), "tools": ["e2e_sleep"]}, "tool.call")

    row = await new_ended_row(api, seen, "api:model-call")
    assert row["outcome"] == "aborted", row
    await asyncio.sleep(6)  # noqa: TID251 — past the tool's own sleep, where a run left going would ask again
    assert len(llm_stub.requests) == 1


async def test_a_client_that_leaves_once_the_run_has_paused_leaves_it_parked_and_answerable(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = person(model_call_stack, uniq)
    question = uniq("still there")
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script(
        [
            {
                "tool_call": {
                    "name": "e2e_model_call_async_ask",
                    "arguments": {"question": question, "expiry_seconds": 3600},
                }
            },
            {"content": "answered later"},
        ]
    )

    await left_at(api, {"input": text_input(uniq("ask")), "tools": ["e2e_model_call_async_ask"]}, "result")

    row = await new_ended_row(api, seen, "api:model-call")
    assert row["outcome"] == "parked", row
    answered = await api.post(f"/api/interactions/{row['interactionId']}/answer", json={"answer": "yes"})
    assert answered["status"] == "answered", answered

    async def went_on() -> bool | None:
        return True if len(llm_stub.requests) == 2 else None

    await wait_for_async(went_on, deadline=SESSION_DEADLINE, message="the answered run never asked the model again")


async def test_a_client_that_leaves_the_json_form_leaves_the_run_to_its_end(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    seen = await seen_runs(api)
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_sleep", "arguments": {"seconds": 3}}}, {"content": "to the end"}])

    call = asyncio.create_task(called(api, {"input": text_input(uniq("sleep")), "tools": ["e2e_sleep"]}))

    async def asked() -> bool | None:
        return True if llm_stub.requests else None

    await wait_for_async(asked, deadline=SESSION_DEADLINE, message="the model was never asked")
    call.cancel()

    row = await new_ended_row(api, seen, "api:model-call")
    assert row["outcome"] == "success", row
    assert len(llm_stub.requests) == 2
