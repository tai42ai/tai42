"""``POST /api/model-call`` refuses an input it cannot run with its text, before the model is called.

Over ``model_call_stack`` as the root key: each refusal of the input's table, and each field validated by its type,
answers its status and its text verbatim, and the scripted model receives no request.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.llmstub import LlmStub
from tai42_e2e.stack import TaiStack

from ._model_call_support import TOOL_TIER_MODEL, refused, text_input

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")

_TITLED = {"title": "Answer", "type": "object", "properties": {"value": {"type": "string"}}}


def _refusals(uniq: Callable[[str], str]) -> list[tuple[dict[str, Any], tuple[int, str]]]:
    """Each refused body and the status and text it is refused with."""
    missing_tool, missing_template, thread = uniq("no_such_tool"), uniq("no-such-template"), uniq("thread")
    no_template = (
        f"references stored id {missing_template!r}, which could not be fetched: "
        f"Template '{missing_template}' not found."
    )
    checkpoint = uniq("checkpoint")
    words = text_input("hello")
    return [
        ({"input": {"text": None, "attachments": []}}, (400, "empty input")),
        ({"input": {"text": ""}}, (400, "empty input")),
        (
            {"input": {"unseen": [{"role": "user", "content": "earlier"}]}, "thread": thread},
            (400, "empty input"),
        ),
        ({"input": words, "surprise": True}, (400, "unknown field surprise")),
        ({"input": {**words, "surprise": True}}, (400, "unknown field input.surprise")),
        (
            {"input": words, "presets": [{"name": "p", "base_tool": "e2e_echo", "fixed_kwarg": {}}]},
            (400, "unknown field presets.0.fixed_kwarg"),
        ),
        ({"input": words, "tools": [missing_tool]}, (404, f"unknown tool: {missing_tool}")),
        (
            {
                "input": words,
                "presets": [
                    {"name": "over_nothing", "base_tool": missing_tool, "description": "d", "fixed_kwargs": {}}
                ],
            },
            (404, f"unknown tool: {missing_tool}"),
        ),
        (
            {
                "input": words,
                "tools": ["e2e_echo"],
                "response_format": {**_TITLED, "title": "e2e_echo"},
                "llm_kwargs": TOOL_TIER_MODEL,
            },
            (400, "duplicate tool name e2e_echo"),
        ),
        (
            {"input": words, "response_format": {"type": "object", "properties": {}}},
            (400, "response_format needs a top-level title"),
        ),
        (
            {
                "input": words,
                "response_format": {"title": "Either", "oneOf": [_TITLED, {"type": "object", "properties": {}}]},
            },
            (400, "response_format oneOf variant 1 needs a non-empty title"),
        ),
        (
            {"input": words, "instructions": {"id": missing_template}},
            (400, f"instructions {no_template}"),
        ),
        (
            {"input": {"text": {"id": missing_template}}},
            (400, f"input.text {no_template}"),
        ),
        (
            {"input": words, "llm_provider": "no-such-provider"},
            (400, "Unsupported chat model provider: 'no-such-provider'"),
        ),
        (
            {"input": {**words, "unseen": [{"role": "user", "content": "earlier"}]}},
            (400, "unseen needs a thread"),
        ),
        ({"input": words, "checkpoint": uniq("checkpoint")}, (400, "checkpoint needs a thread")),
        ({"input": words, "checkpoint_provider": "memory"}, (400, "checkpoint_provider needs a thread")),
        (
            {"input": {**words, "unseen": [{"role": "system", "content": "earlier"}]}, "thread": thread},
            (400, "unseen line 0 needs role user or assistant and a content or an attachment"),
        ),
        (
            {"input": {**words, "unseen": [{"role": "user", "content": " "}]}, "thread": thread},
            (400, "unseen line 0 needs role user or assistant and a content or an attachment"),
        ),
        (
            {"input": words, "thread": thread, "checkpoint_provider": "no-such-store"},
            (400, "Unsupported checkpoint provider: 'no-such-store'; known: memory, postgres, redis, sqlite"),
        ),
        (
            {"input": words, "thread": thread, "checkpoint": checkpoint},
            (400, f"checkpoint {checkpoint} is not a checkpoint of thread {thread}"),
        ),
    ]


async def test_each_refusal_of_the_input_answers_its_text_and_calls_no_model(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    llm_stub.reset()
    for body, (status, text) in _refusals(uniq):
        assert await refused(api, body) == (status, text), body
    assert llm_stub.requests == []


@pytest.mark.parametrize(
    "field",
    [
        pytest.param({"max_steps": 0}, id="max_steps 0"),
        pytest.param({"thread": " "}, id="a blank thread"),
        pytest.param({"input": {"text": "look", "attachments": [{"url": "ftp://example.com/a.png"}]}}, id="ftp"),
        pytest.param(
            {"input": {"text": "look", "attachments": [{"url": "data:text/plain;base64,aGk="}]}}, id="data of no image"
        ),
    ],
)
async def test_a_field_its_type_refuses_is_a_400(
    model_call_stack: TaiStack, llm_stub: LlmStub, field: dict[str, Any]
) -> None:
    llm_stub.reset()
    status, _ = await refused(model_call_stack.api(), {"input": text_input("hello"), **field})
    assert status == 400
    assert llm_stub.requests == []
