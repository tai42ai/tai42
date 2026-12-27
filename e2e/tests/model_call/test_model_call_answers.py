"""``POST /api/model-call`` answers: the model's text, its tools' calls, a preset, a structured answer, and the
call's ends that are no answer.

Over ``model_call_stack`` as the root key, the scripted stub the model: a call with text alone answers the stub's text
with its row (``kind: model-call``, door ``api:model-call``) and its usage; a stored template is a whole
``input.text``; a tool of the reach called by the model is recorded under the row's ``calls`` and its result reaches
the model's next request; a tool's failure and a tool name the loop does not bind each reach the model as a tool
message and the loop goes on; a preset of ``presets`` is deferred, listed in the prompt's block and found by
``tool_search``; ``response_format`` answers the validated object, and answers that never match it end the call with
its ``422`` once the re-prompts are spent; the step bound ends the call with its ``422`` after exactly ``max_steps``
requests; the provider's refusal is a ``502`` and a response with no usage figures a ``502`` of its own; a saved model
call, a preset over ``model_call``, answers through ``POST /api/run-tool`` with the preset on its row; one a tool run
dispatches has no row of its own; and a synchronous call past the turn budget is a ``504``.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tai42_kit.llm.tools_on_demand import CALL_TOOL_NAME, TOOL_SEARCH_NAME

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.restarts import deployment_settings
from tai42_e2e.runs_index import listed
from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_runs import run_answer

from ._model_call_support import (
    MODEL_CALL_TOOL,
    called,
    ended_row,
    holds,
    refused,
    sent_messages,
    text_input,
    tool_messages,
)

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")


async def test_a_call_with_text_alone_answers_the_model_s_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    question, answer = uniq("question"), uniq("answer")
    llm_stub.reset()
    llm_stub.script([{"content": answer, "usage": {"input_tokens": 11, "output_tokens": 7}}])

    body = await called(api, {"input": text_input(question)})

    assert body["answer"] == answer
    assert (body["usage"]["input_tokens"], body["usage"]["output_tokens"]) == (11, 7)
    assert holds(sent_messages(llm_stub), question)
    row = await ended_row(api, body["run_id"])
    assert (row["kind"], row["door"], row["tool"], row["outcome"]) == (
        "model-call",
        "api:model-call",
        MODEL_CALL_TOOL,
        "success",
    )
    assert (row["inputTokens"], row["outputTokens"]) == (11, 7)


async def test_a_stored_template_is_the_input_s_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    template_id, name = f"{uniq('question')}.txt", uniq("name")
    await api.post("/api/upload-template", json={"path": template_id, "content": "who is {{ name }}?"})
    llm_stub.reset()
    llm_stub.script([{"content": "rendered"}])

    body = await called(api, {"input": {"text": {"id": template_id, "kwargs": {"name": name}}}})

    assert body["answer"] == "rendered"
    assert holds(sent_messages(llm_stub), f"who is {name}?")


async def test_a_tool_the_model_calls_is_recorded_on_the_row_and_its_result_reaches_the_model(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    payload = uniq("payload")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_echo", "arguments": {"payload": payload}}}, {"content": "echoed"}])

    body = await called(api, {"input": text_input(uniq("echo it")), "tools": ["e2e_echo"]})

    assert body["answer"] == "echoed"
    assert len(llm_stub.requests) == 2
    assert any(payload in text for text in tool_messages(sent_messages(llm_stub)))
    row = await ended_row(api, body["run_id"])
    assert row["kind"] == "model-call"
    assert [(call["name"], call["ok"]) for call in row["calls"]] == [("e2e_echo", True)]


async def test_a_tool_s_failure_reaches_the_model_and_the_loop_goes_on(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    failure = uniq("broken")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_fail", "arguments": {"message": failure}}}, {"content": "recovered"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("fail")), "tools": ["e2e_fail"]})

    assert body["answer"] == "recovered"
    assert any(failure in text for text in tool_messages(sent_messages(llm_stub)))


async def test_a_tool_name_the_loop_does_not_bind_is_answered_by_the_library_and_the_loop_goes_on(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    unbound = uniq("unbound_tool")
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": unbound, "arguments": {}}}, {"content": "went on"}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("call it")), "tools": ["e2e_echo"]})

    assert body["answer"] == "went on"
    (answered,) = tool_messages(sent_messages(llm_stub))
    assert answered.startswith(f"Error: {unbound} is not a valid tool, try one of ["), answered


async def test_a_preset_of_presets_is_deferred_listed_in_the_prompt_s_block_and_found_by_tool_search(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    preset = uniq("echo_preset")
    payload = uniq("fixed")
    llm_stub.reset()
    llm_stub.script(
        [
            {"tool_call": {"name": TOOL_SEARCH_NAME, "arguments": {"query": preset}}},
            {"tool_call": {"name": CALL_TOOL_NAME, "arguments": {"name": preset, "arguments": "{}"}}},
            {"content": "preset ran"},
        ]
    )

    body = await called(
        model_call_stack.api(),
        {
            "input": text_input(uniq("use the preset")),
            "presets": [
                {
                    "name": preset,
                    "base_tool": "e2e_echo",
                    "description": "echoes its fixed payload",
                    "fixed_kwargs": {"payload": payload},
                }
            ],
        },
    )

    assert body["answer"] == "preset ran"
    first, second = (
        [tool["function"]["name"] for tool in request.get("tools") or []] for request in llm_stub.requests[:2]
    )
    assert first == second == [TOOL_SEARCH_NAME, CALL_TOOL_NAME]
    assert holds(sent_messages(llm_stub, 0), f"- {preset}: echoes its fixed payload")
    searched, answered = tool_messages(sent_messages(llm_stub))
    assert preset in searched
    assert payload in answered


#: The schema of a structured answer.
_PLACE = {
    "title": "Place",
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}


async def test_response_format_answers_the_validated_object(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    city = uniq("city")
    llm_stub.reset()
    llm_stub.script([{"content": f'{{"city": "{city}"}}'}])

    body = await called(model_call_stack.api(), {"input": text_input(uniq("where")), "response_format": _PLACE})

    assert body["answer"] == {"city": city}


async def test_answers_that_never_match_the_response_format_end_the_call_with_its_422(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": '{"town": "elsewhere"}'} for _ in range(5)])

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("where")), "response_format": _PLACE})

    assert answer == (422, "the model produced no output matching response_format after 4 attempts")
    assert len(llm_stub.requests) == 4


async def test_the_step_bound_ends_the_call_after_exactly_max_steps_requests(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_echo", "arguments": {"payload": uniq("again")}}} for _ in range(3)])

    answer = await refused(
        model_call_stack.api(), {"input": text_input(uniq("loop")), "tools": ["e2e_echo"], "max_steps": 2}
    )

    assert answer == (422, "the model call reached its step bound (2) without an answer")
    assert len(llm_stub.requests) == 2


async def test_the_provider_s_refusal_is_a_502_with_its_text(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    refusal = uniq("the request was refused")
    llm_stub.reset()
    llm_stub.script([{"refusal": {"status": 400, "type": "invalid_request_error", "message": refusal}}])

    status, error = await refused(model_call_stack.api(), {"input": text_input(uniq("refuse me"))})

    assert status == 502
    assert error.startswith("the model refused the request: "), error
    assert refusal in error


async def test_a_response_with_no_usage_figures_ends_the_call_with_its_502(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"content": uniq("unmetered"), "usage": None}])

    answer = await refused(model_call_stack.api(), {"input": text_input(uniq("count me"))})

    assert answer == (502, "the model's response carried no usage figures")


async def test_a_saved_model_call_answers_through_the_tools_door_with_its_preset_on_the_row(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    name, instructions, answer = uniq("saved_call"), uniq("be brief"), uniq("saved answer")
    await api.post(
        "/api/presets",
        json={
            "name": name,
            "base_tool": MODEL_CALL_TOOL,
            "description": "a saved model call",
            "fixed_kwargs": {"instructions": {"content": instructions}},
        },
    )
    llm_stub.reset()
    llm_stub.script([{"content": answer}])

    ran = await run_answer(api, name, {"input": text_input(uniq("ask"))})

    assert (ran["kind"], ran["result"]) == ("result", answer), ran
    assert holds(sent_messages(llm_stub), instructions)
    (row,) = await listed(api, preset=name)
    assert (row["kind"], row["door"], row["preset"]) == ("model-call", "api:tools", name)


async def test_a_model_call_a_tool_run_dispatches_has_no_row_of_its_own(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    answer = uniq("nested answer")
    seen = {row["runId"] for row in await listed(api)}
    llm_stub.reset()
    llm_stub.script([{"content": answer}])

    nested = {"tool_name": MODEL_CALL_TOOL, "arguments": {"input": text_input(uniq("ask"))}}
    ran = await run_answer(api, "run_tool", nested)

    assert (ran["kind"], ran["result"]) == ("result", answer), ran
    (row,) = [row for row in await listed(api) if row["runId"] not in seen]
    assert (row["kind"], row["door"], row["tool"]) == ("tool", "api:tools", "run_tool")


@pytest.mark.needs("process:restart", "mutable")
async def test_a_synchronous_call_past_the_turn_budget_is_a_504(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    llm_stub.reset()
    llm_stub.script([{"tool_call": {"name": "e2e_sleep", "arguments": {"seconds": 6}}}, {"content": "too late"}])

    with deployment_settings(model_call_stack, {"TAI_TURN_TIMEOUT_SECONDS": "2"}):
        answer = await refused(model_call_stack.api(), {"input": text_input(uniq("take long")), "tools": ["e2e_sleep"]})

    assert answer == (504, "turn exceeded the 2s turn timeout")
