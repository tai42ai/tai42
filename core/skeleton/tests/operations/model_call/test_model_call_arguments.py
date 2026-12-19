"""A call's arguments read once for both faces: what each refusal of their shape says, in the same words on each."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.operations.model_call.arguments import read_arguments
from tai42_skeleton.operations.model_call.input import ModelCallRequest
from tai42_skeleton.routers.model_call import call_model

from ..._http_requests import http_request
from ._rig import on_the_platform

_SUBJECT = {"target_kind": "tool", "target_name": "t", "kind": "person", "key": "k"}


def _refusal(body: dict[str, Any]) -> str:
    with pytest.raises(BadRequestError) as raised:
        read_arguments(ModelCallRequest, body)
    return raised.value.message


@pytest.mark.parametrize(
    ("body", "place"),
    [
        ({"colour": 1}, "colour"),
        ({"input": {"text": "a", "colour": 1}}, "input.colour"),
        ({"input": {"text": {"id": "t", "colour": 1}}}, "input.text.colour"),
        ({"input": {"attachments": ["m1", {"file": "r", "colour": 1}]}}, "input.attachments.1.colour"),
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


@pytest.mark.usefixtures("preset_use_admitted", "door_context", "preset_manager_restored")
async def test_the_operation_refuses_through_the_tool_face_in_the_routes_words(monkeypatch: pytest.MonkeyPatch) -> None:
    arguments = {"input": {"text": "hi"}, "thread": " "}
    response = await call_model(
        http_request(
            "POST", "/api/model-call", body=json.dumps(arguments).encode(), headers={"content-type": "application/json"}
        )
    )
    async with on_the_platform(monkeypatch) as app:
        with pytest.raises(ToolError) as raised:
            await app.tools.run_tool("model_call", arguments)
    assert str(raised.value) == json.loads(bytes(response.body))["error"]
    assert str(raised.value) == "invalid model call: thread: String should match pattern '\\S'"
