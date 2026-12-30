"""A call's arguments read once for both faces: what each refusal of their shape says, in the same words on each."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.arguments import read_arguments
from tai42_skeleton.operations.model_call.input import ModelCallRequest
from tai42_skeleton.routers.model_call import call_model
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from ..._fakes.scripted_chat import answer
from ..._http_requests import http_request
from ._rig import Rig, RigTool, on_the_platform, rig_bound

_SUBJECT = {"target_kind": "tool", "target_name": "t", "kind": "person", "key": "k"}

_ROUTE_PREFIX = "invalid model call: "
_TOOL_PREFIX = "Error calling tool 'model_call': invalid arguments: "


def _refusal(body: dict[str, Any]) -> str:
    with pytest.raises(BadRequestError) as raised:
        read_arguments(ModelCallRequest, body)
    return raised.value.message


@pytest.mark.parametrize(
    ("body", "place"),
    [
        ({"colour": 1}, "colour"),
        ({"input": {"text": "a", "colour": 1}}, "input.colour"),
        ({"input": {"unseen": [{"role": "user", "colour": 1}]}}, "input.unseen.0.colour"),
        ({"instructions": {"content": "a", "colour": 1}}, "instructions.colour"),
        ({"presets": [{"name": "p", "base_tool": "send", "fixed_kwarg": {"to": "me"}}]}, "presets.0.fixed_kwarg"),
        ({"subject": {**_SUBJECT, "colour": 1}}, "subject.colour"),
    ],
)
def test_an_unknown_key_is_refused_by_its_place(body: dict[str, Any], place: str) -> None:
    assert _refusal(body) == f"unknown field {place}"


def test_a_key_another_form_of_an_attachment_takes_is_no_unknown_field() -> None:
    refusal = _refusal({"input": {"attachments": [{"url": "ftp://example.com/a.png"}]}})
    assert refusal.startswith("invalid model call: input.attachments.0: ")
    assert "an image URL is an absolute http or https URL" in refusal


def test_the_keys_of_a_value_the_caller_shapes_are_its_own() -> None:
    body = {
        "presets": [{"name": "p", "base_tool": "send", "fixed_kwargs": {"colour": 1}}],
        "response_format": {"title": "T", "colour": 1},
        "llm_kwargs": {"colour": 1},
    }
    assert read_arguments(ModelCallRequest, body).model_dump(exclude_unset=True) == body
    assert _refusal({**body, "max_steps": 0}) == "invalid model call: max_steps: Input should be greater than 0"


_AT_BOTH_FACES = [
    pytest.param({"colour": 1}, "", "unknown field colour", id="an unknown key"),
    pytest.param({"colour": 1, "size": 2}, "", "unknown field colour; unknown field size", id="two unknown keys"),
    pytest.param(
        {"input": {"text": "a", "colour": 1}, "max_steps": 0},
        _ROUTE_PREFIX,
        "unknown field input.colour; max_steps: Input should be greater than 0",
        id="an unknown key beside a broken rule",
    ),
    pytest.param({"max_steps": 0}, _ROUTE_PREFIX, "max_steps: Input should be greater than 0", id="a broken rule"),
    pytest.param(
        {"context_overflow": {"summarization": {"trigger_tokens": 0}}},
        _ROUTE_PREFIX,
        "context_overflow.summarization.trigger_tokens: Input should be greater than 0",
        id="a summary trigger of 0",
    ),
    pytest.param(
        {"context_overflow": {"summarization": {"keep_messages": 0}}},
        _ROUTE_PREFIX,
        "context_overflow.summarization.keep_messages: Input should be greater than 0",
        id="a summary that keeps 0 messages",
    ),
    pytest.param(
        {"input": {"text": {"id": "t", "colour": 1}}},
        "",
        "unknown field input.text.colour",
        id="an unknown key in one form of a value",
    ),
    pytest.param(
        {"input": {"attachments": ["m1", {"file": "r", "colour": 1}]}},
        "",
        "unknown field input.attachments.1.colour",
        id="an unknown key in one of several forms of a value",
    ),
    pytest.param(
        {"llm_provider": 5}, _ROUTE_PREFIX, "llm_provider: Input should be a valid string", id="a value of a wrong type"
    ),
    pytest.param(
        {"input": {"text": "hi"}, "thread": " "},
        _ROUTE_PREFIX,
        "thread: String should match pattern '\\S'",
        id="a blank thread",
    ),
    pytest.param(
        {"input": {"text": "hi"}, "thread": "t", "checkpoint": " "},
        _ROUTE_PREFIX,
        "checkpoint: String should match pattern '\\S'",
        id="a blank checkpoint",
    ),
    pytest.param(
        {"input": {"text": "hi"}, "thread": "t", "checkpoint_provider": " "},
        _ROUTE_PREFIX,
        "checkpoint_provider: String should match pattern '\\S'",
        id="a blank checkpoint_provider",
    ),
]


async def _route_refusal(arguments: dict[str, Any]) -> str:
    response = await call_model(
        http_request(
            "POST", "/api/model-call", body=json.dumps(arguments).encode(), headers={"content-type": "application/json"}
        )
    )
    assert response.status_code == 400
    return json.loads(bytes(response.body))["error"]


async def _tool_refusal(monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]) -> str:
    async with on_the_platform(monkeypatch) as app:
        with pytest.raises((ToolError, ToolArgumentsRefusedError)) as raised:
            await app.tools.run_tool("model_call", arguments)
    return str(raised.value)


@pytest.mark.usefixtures("preset_use_admitted", "door_context", "preset_manager_restored")
@pytest.mark.parametrize(("arguments", "route_prefix", "refusals"), _AT_BOTH_FACES)
async def test_both_faces_name_every_refusal_of_the_arguments_in_the_same_words(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], route_prefix: str, refusals: str
) -> None:
    assert await _route_refusal(arguments) == route_prefix + refusals
    assert await _tool_refusal(monkeypatch, arguments) == _TOOL_PREFIX + refusals


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with rig_bound(monkeypatch) as bound:
        bound.tools.add(RigTool(name="send", run=lambda: "sent"))
        yield bound


_PRESET = {"name": "send_card", "base_tool": "send", "description": "Send a card."}


async def test_a_stop_after_a_tool_and_after_a_preset_of_the_call_is_taken(rig: Rig) -> None:
    rig.script(answer("done"))
    stops = ["send", "send_card"]
    assert await rig.call(input={"text": "hi"}, tools=["send"], presets=[_PRESET], stop_after_tools=stops) == "done"


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        pytest.param(
            {"tools": ["send"], "stop_after_tools": ["send", "gone"]},
            "stop_after_tools names 'gone', which is no tool or preset of this call",
            id="a name the call does not bind",
        ),
        pytest.param(
            {"tools": ["send"], "stop_after_tools": ["send"], "response_format": {"title": "T", "type": "object"}},
            "stop_after_tools cannot stand beside response_format: a turn that ends on a tool has no answer to shape",
            id="beside a response format",
        ),
    ],
)
async def test_a_stop_that_cannot_be_served_is_refused_before_any_model_request(
    rig: Rig, arguments: dict[str, Any], refusal: str
) -> None:
    model = rig.script(answer("never"))
    with pytest.raises(BadRequestError) as raised:
        await rig.call(input={"text": "hi"}, thread="t", **arguments)
    assert raised.value.message == refusal
    assert (model.sent, rig.active) == ([], [])
