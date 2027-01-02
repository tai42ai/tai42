"""A mounted tool's schema and its call's span treat as a secret each argument its server's schema marks one.

The server gets the value.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.secrets import mask_secrets
from tai42_kit.utils.data.json_schema_util.argument_schema import ArgumentSchema

from tai42_skeleton.app.instance import app

from .._fakes.mcp_surface import clean_server
from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.remote_mcp_tool import WireClient, served, tool_result

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]

_TEXT = {"type": "string"}
_MARKED = {**_TEXT, "writeOnly": True}


def _object(properties: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **more}


@pytest.mark.parametrize(
    ("input_schema", "arguments", "steps"),
    [
        pytest.param(_object({"token": _MARKED}), {"token": "v"}, ("token",), id="field"),
        pytest.param(
            _object({"env": {"type": "object", "additionalProperties": _MARKED}}),
            {"env": {"KEY": "v"}},
            ("env", "KEY"),
            id="map-value",
        ),
        pytest.param(
            _object({"keys": {"type": "array", "items": _MARKED}}), {"keys": ["v"]}, ("keys", 0), id="list-item"
        ),
        pytest.param(
            _object({"token": {"anyOf": [_MARKED, {"type": "null"}]}}), {"token": "v"}, ("token",), id="any-of-option"
        ),
        pytest.param(_object({"id": _TEXT}, additionalProperties=_MARKED), {"key": "v"}, ("key",), id="undeclared"),
        pytest.param({"type": "object", "additionalProperties": _MARKED}, {"key": "v"}, ("key",), id="map-root"),
        pytest.param(
            {"oneOf": [_object({"token": _MARKED}, writeOnly=True), _object({"id": _TEXT})]},
            {"token": "v"},
            ("token",),
            id="one-of-several-inputs",
        ),
    ],
)
def test_the_bound_tool_marks_what_its_server_marks_and_sends_the_value(
    input_schema: dict[str, Any], arguments: dict[str, Any], steps: tuple[str | int, ...]
) -> None:
    client = WireClient(tool_result())

    async def bound() -> dict[str, Any]:
        async with served(input_schema, client) as name:
            await app.tools.run_tool(name, arguments)
            return (await app.tools.get_tool(name)).parameters

    schema = ArgumentSchema(asyncio.run(bound()))
    place = schema.arguments()
    for step in steps:
        place = schema.below(place, step)
    assert place.secret
    assert client.sent == [arguments]


_CREDENTIAL = _object({"key": _MARKED})


@pytest.mark.parametrize(
    "login",
    [
        pytest.param({"$defs": {"Credential": _CREDENTIAL}, "$ref": "#/$defs/Credential"}, id="nested-definition"),
        pytest.param({"$ref": "#/definitions/Box%3CCredential%3E"}, id="percent-encoded"),
    ],
)
def test_the_call_s_span_wraps_a_secret_its_server_marks_through_a_reference(
    recording_monitoring: RecordingMonitoring, login: dict[str, Any]
) -> None:
    recording_monitoring.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    input_schema = _object({"login": login}, definitions={"Box<Credential>": _CREDENTIAL})
    arguments = {"login": {"key": "v"}}

    async def called() -> None:
        async with served(input_schema, client) as name:
            await app.tools.run_tool(name, arguments)

    asyncio.run(called())

    (span,) = [span for span in recording_monitoring.writer.spans if span["name"] == "mcp-call:probe"]
    assert mask_secrets(span["input"]) == {"login": {"key": "[secret]"}}
    assert client.sent == [arguments]
