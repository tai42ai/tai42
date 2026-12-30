"""A model call that names the tools its turn ends after, in ``stop_after_tools``.

Over ``model_call_stack``: a step of such a tool that answered ends the run with no further model request, its stream
showing the tool's call and result, no ``message.final``, and a ``result`` whose ``answer`` is null; the same tool
failing is answered by the model; a conversation route's turn that ends so delivers nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.api_routes import api_route, route_message, route_outcome
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_setup import person_key
from tai42_e2e.stack import TaiStack

from ._model_call_support import MODEL_CALL_TOOL, ended_row, sent_messages, slug, streamed, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "store:redis", "setting:checkpoint:redis")

#: The probe tool that fails as many times as its call says, then answers.
_STOP_TOOL = "e2e_fail_until"

_WAIT_SECONDS = 20


def _calling(key: str, *, failures: int) -> dict[str, Any]:
    """The scripted turn that calls the stop tool, which fails its first ``failures`` calls under ``key``."""
    return {"tool_call": {"name": _STOP_TOOL, "arguments": {"key": key, "failures": failures}}}


async def test_a_stop_tool_that_answers_ends_the_stream_with_no_final_message_and_a_null_answer(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    llm_stub.reset()
    llm_stub.script([_calling(uniq("answers"), failures=0)])

    frames = await streamed(
        api, {"input": text_input(uniq("do it")), "tools": [_STOP_TOOL], "stop_after_tools": [_STOP_TOOL]}
    )

    names = [name for name, _ in frames]
    assert names[-2:] == ["usage", "result"], names
    assert names.index("tool.call") < names.index("tool.result"), names
    assert "message.final" not in names
    by_name = dict(frames)
    assert (by_name["tool.result"]["name"], by_name["tool.result"]["ok"]) == (_STOP_TOOL, True)
    assert by_name["result"]["answer"] is None
    assert len(llm_stub.requests) == 1
    assert (await ended_row(api, by_name["result"]["run_id"]))["outcome"] == "success"


async def test_a_stop_tool_that_fails_is_answered_by_the_model(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    answer = uniq("it failed")
    llm_stub.reset()
    llm_stub.script([_calling(uniq("fails"), failures=1), {"content": answer}])

    frames = await streamed(
        model_call_stack.api(),
        {"input": text_input(uniq("do it")), "tools": [_STOP_TOOL], "stop_after_tools": [_STOP_TOOL]},
    )

    by_name = dict(frames)
    assert (by_name["tool.result"]["name"], by_name["tool.result"]["ok"]) == (_STOP_TOOL, False)
    assert by_name["message.final"]["text"] == answer
    assert by_name["result"]["answer"] == answer
    assert len(llm_stub.requests) == 2
    assert len(tool_messages(sent_messages(llm_stub))) == 1


@pytest.mark.needs("setting:conversations:redis")
async def test_a_route_s_turn_that_ends_on_a_stop_tool_delivers_nothing(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    key = person_key(model_call_stack, uniq)
    api = key.api(model_call_stack.base_url())
    route = slug(uniq, "mc-stop-route")
    await api_route(
        api,
        route,
        "tool",
        MODEL_CALL_TOOL,
        key.key_id,
        start_expr={
            "content": f'{{input: {{text: .message}}, tools: ["{_STOP_TOOL}"], stop_after_tools: ["{_STOP_TOOL}"]}}'
        },
    )
    llm_stub.reset()
    llm_stub.script([_calling(uniq("route"), failures=0)])

    sent = await route_message(api, route, uniq("mc-user"), uniq("do it"), wait_seconds=_WAIT_SECONDS)

    assert sent["answer"]["status"] == "silent", sent
    assert "answer" not in sent["answer"], sent
    record = await route_outcome(api, route, sent["message_id"])
    assert (record["answer_status"], record["answer"]) == ("silent", None), record
    assert len(llm_stub.requests) == 1
