"""The seam's refusals of a tool call inside a model call: each reaches the model as an error tool message in the
seam's own words, and the loop makes its next request.

Over ``model_call_stack``: a ``fenced`` tool a person's call names is left out of that person's reach, so the model's
call of it is answered by the library's message, while a preset of ``presets`` over it reaches the tier fence; a
projected operation whose path argument the identity's authorization refuses, called directly and through a preset;
a registered preset deleted while the run goes, called directly and through a preset of ``presets``; and a reach
tool called with arguments its schema refuses.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tai42_e2e.httpapi import ApiClient
from tai42_e2e.llmstub import LlmStub
from tai42_e2e.session_setup import person
from tai42_e2e.stack import TaiStack

from ._model_call_support import called, registered_preset, sent_messages, text_input, tool_messages

pytestmark = pytest.mark.needs("helper:llm", "probe-tools", "setting:checkpoint:redis")

_FENCED = "e2e_fenced_probe"
_FENCE_TEXT = f"tool {_FENCED!r} is fenced and may be run only by an administrator"
_DELETE_PRESET = "delete_preset"
_NOT_A_SEGMENT = f"access denied: path argument 'name' for {_DELETE_PRESET!r} is not a path segment"


def _preset_of(name: str, base_tool: str, fixed: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "base_tool": base_tool, "description": "a preset of the call", "fixed_kwargs": fixed}


async def _answered(
    api: ApiClient, llm_stub: LlmStub, calls: list[tuple[str, dict[str, Any]]], body: dict[str, Any]
) -> list[str]:
    """The tool messages of the request after ``calls``, each a step of the scripted model, the call answered."""
    llm_stub.reset()
    llm_stub.script([*({"tool_call": {"name": name, "arguments": args}} for name, args in calls), {"content": "on"}])

    answer = await called(api, body)

    assert answer["answer"] == "on"
    assert len(llm_stub.requests) == len(calls) + 1
    return tool_messages(sent_messages(llm_stub))


async def test_a_fenced_tool_named_by_a_person_is_out_of_their_reach_and_answered_by_the_library(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    (answered,) = await _answered(
        person(model_call_stack, uniq),
        llm_stub,
        [(_FENCED, {})],
        {"input": text_input(uniq("run the fenced tool")), "tools": [_FENCED]},
    )

    assert answered.startswith(f"Error: {_FENCED} is not a valid tool, try one of ["), answered


async def test_a_preset_over_a_fenced_tool_reaches_the_tier_fence(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    preset = uniq("fenced_preset")

    (answered,) = await _answered(
        person(model_call_stack, uniq),
        llm_stub,
        [(preset, {})],
        {"input": text_input(uniq("run it through a preset")), "presets": [_preset_of(preset, _FENCED, {})]},
    )

    assert _FENCE_TEXT in answered, answered


async def test_a_call_the_identity_s_authorization_refuses_reaches_the_model_in_its_words(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    preset = uniq("refused_preset")

    direct, through_preset = await _answered(
        model_call_stack.api(),
        llm_stub,
        [(_DELETE_PRESET, {"name": ".."}), (preset, {})],
        {
            "input": text_input(uniq("delete what may not be named")),
            "tools": [_DELETE_PRESET],
            "presets": [_preset_of(preset, _DELETE_PRESET, {"name": ".."})],
        },
    )

    assert _NOT_A_SEGMENT in direct, direct
    assert _NOT_A_SEGMENT in through_preset, through_preset


async def test_a_tool_deleted_while_the_run_goes_reaches_the_model_as_an_unknown_tool(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    api = model_call_stack.api()
    deleted = await registered_preset(api, uniq("deleted_mid_run"), "e2e_echo", {"payload": "gone"})
    over_deleted = uniq("over_deleted")

    deleting, direct, through_preset = await _answered(
        api,
        llm_stub,
        [(_DELETE_PRESET, {"name": deleted}), (deleted, {}), (over_deleted, {})],
        {
            "input": text_input(uniq("delete then call")),
            "tools": [_DELETE_PRESET, deleted],
            "presets": [_preset_of(over_deleted, deleted, {})],
        },
    )

    assert deleted in deleting, deleting
    assert f"unknown tool: {deleted}" in direct, direct
    assert f"unknown tool: {deleted}" in through_preset, through_preset


async def test_a_reach_tool_called_with_arguments_its_schema_refuses_is_the_tool_s_error(
    model_call_stack: TaiStack, llm_stub: LlmStub, uniq: Callable[[str], str]
) -> None:
    (answered,) = await _answered(
        model_call_stack.api(),
        llm_stub,
        [("e2e_echo", {"unexpected": 1})],
        {"input": text_input(uniq("call it with a wrong field")), "tools": ["e2e_echo"]},
    )

    assert "Error calling tool 'e2e_echo': invalid arguments: " in answered, answered
