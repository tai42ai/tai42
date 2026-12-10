"""The arguments a remote MCP tool call puts on the wire, and the span that records them.

The adapter validates the caller's arguments against the tool's declared input schema and
sends the validated dump: an object whose schema leaves ``additionalProperties`` absent
keeps every key the caller put in it, an object that declares it ``false`` refuses an
undeclared key with a validation error before anything is sent, and the call's span holds
the arguments as they went out. The root object is honoured the same way at every door the
bound tool is called through.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import mcp.types
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from tai42_contract.monitoring import MonitoringLevel, SpanKind

from tai42_skeleton.app.instance import app
from tai42_skeleton.exceptions.exceptions import TaiValidationError
from tai42_skeleton.monitoring import init_monitoring, reset_monitoring
from tai42_skeleton.tools.adapters.mcp_tool_to_func import mcp_tool_to_func
from tai42_skeleton.tools.binding.surface import remove_surface_tool

from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.remote_mcp_tool import WireClient, remote_tool, served, server_config, tool_result, wire


def _call(tool: mcp.types.Tool, client: WireClient, **kwargs: Any) -> Any:
    func = mcp_tool_to_func(server_config(), tool, name="probe", module="mod")
    with wire(client):
        return asyncio.run(func(**kwargs))


_STRICT = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}


@pytest.mark.parametrize(
    "object_schema",
    [{"type": "object"}, {"type": "object", "properties": {}}, {"type": "object", "properties": {"a": {}}}],
    ids=["bare-object", "empty-properties", "declared-property"],
)
def test_an_object_without_additional_properties_reaches_the_wire_whole(object_schema: dict[str, Any]) -> None:
    tool = remote_tool(
        {
            "type": "object",
            "properties": {"options": object_schema, "rows": {"type": "array", "items": object_schema}},
            "required": ["options"],
        }
    )
    client = WireClient(tool_result())
    caller = {"options": {"a": 1, "k": "v", "n": {"m": [1]}}, "rows": [{"a": 2, "k": "w"}]}
    _call(tool, client, **caller)
    assert client.sent == [caller]


def test_an_undeclared_key_under_additional_properties_false_is_refused_before_sending() -> None:
    tool = remote_tool({"type": "object", "properties": {"options": _STRICT}, "required": ["options"]})
    client = WireClient(tool_result())
    with pytest.raises(ValidationError) as excinfo:
        _call(tool, client, options={"a": "x", "k": 1})
    assert excinfo.value.errors()[0]["type"] == "extra_forbidden"
    assert client.sent == []


# -- the root object, through the doors ----------------------------------------

# Each root shape with the caller arguments it keeps and the ones it refuses; the bound
# tool advertises the root as open or closed as the remote schema declares it.
_OPEN = {"type": "object", "properties": {"a": {"type": "string"}}}
_BARE = {"type": "object"}
_MAP = {"type": "object", "additionalProperties": {"type": "string"}}
_MAP_ANY = {"type": "object", "additionalProperties": True}
_TYPED_OPEN = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": {"type": "integer"}}
_DECLARES_EXTRA = {"type": "object", "properties": {"extra": {"type": "string"}}}

_ROOTS = [
    pytest.param(_OPEN, {"a": "x", "k": 1}, id="no-additional-properties"),
    pytest.param(_BARE, {"k": 1}, id="bare-object"),
    pytest.param(_MAP, {"k": "v"}, id="typed-map"),
    pytest.param(_MAP_ANY, {"k": {"n": [1]}}, id="any-map"),
    pytest.param(_TYPED_OPEN, {"a": "x", "k": 1}, id="typed-extras"),
    pytest.param(_DECLARES_EXTRA, {"extra": "x", "k": 1}, id="declares-extra"),
]
_REFUSED = [
    pytest.param(_STRICT, {"a": "x", "k": 1}, id="additional-properties-false"),
    pytest.param(_MAP, {"k": 1}, id="typed-map"),
    pytest.param(_TYPED_OPEN, {"a": "x", "k": "s"}, id="typed-extras"),
]


@pytest.fixture(autouse=True)
def _clean_server() -> Iterator[None]:
    async def _clear() -> None:
        for tool in list(await app._fast_mcp.local_provider.list_tools()):
            remove_surface_tool(app._fast_mcp, tool.name)

    asyncio.run(_clear())
    yield
    asyncio.run(_clear())


async def _through_run_tool(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name:
        return await app.tools.run_tool(name, arguments)


async def _through_the_mcp_edge(input_schema: dict[str, Any], client: WireClient, arguments: dict[str, Any]) -> Any:
    async with served(input_schema, client) as name, Client(app._fast_mcp) as mcp_client:
        return await mcp_client.call_tool(name, arguments)


_DOORS = [pytest.param(_through_run_tool, id="run_tool"), pytest.param(_through_the_mcp_edge, id="mcp-edge")]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize(("input_schema", "arguments"), _ROOTS)
def test_an_open_root_sends_every_key_the_caller_gave(
    door: Any, input_schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    client = WireClient(tool_result())
    asyncio.run(door(input_schema, client, arguments))
    assert client.sent == [arguments]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize("prop", ["root", "arguments", "kwargs"])
def test_a_property_named_like_an_adapter_argument_reaches_the_wire(door: Any, prop: str) -> None:
    input_schema = {"type": "object", "properties": {prop: {"type": "string"}}, "required": [prop]}
    client = WireClient(tool_result())
    asyncio.run(door(input_schema, client, {prop: "x", "k": 1}))
    assert client.sent == [{prop: "x", "k": 1}]


@pytest.mark.parametrize("door", _DOORS)
@pytest.mark.parametrize(("input_schema", "arguments"), _REFUSED)
def test_a_key_the_root_does_not_admit_is_refused_before_sending(
    door: Any, input_schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    client = WireClient(tool_result())
    with pytest.raises((ValidationError, ToolError)):
        asyncio.run(door(input_schema, client, arguments))
    assert client.sent == []


@pytest.mark.parametrize(
    ("input_schema", "advertised_extra"),
    [
        pytest.param(_OPEN, None, id="no-additional-properties"),
        pytest.param(_BARE, None, id="bare-object"),
        pytest.param(_MAP, {"type": "string"}, id="typed-map"),
        pytest.param(_TYPED_OPEN, {"type": "integer"}, id="typed-extras"),
        pytest.param(_STRICT, False, id="additional-properties-false"),
    ],
)
def test_the_bound_tool_advertises_the_remote_roots_openness(
    input_schema: dict[str, Any], advertised_extra: Any
) -> None:
    async def advertised() -> dict[str, Any]:
        async with served(input_schema, WireClient(tool_result())) as name:
            return (await app.tools.get_tool(name)).parameters

    parameters = asyncio.run(advertised())
    assert parameters.get("additionalProperties") == advertised_extra
    assert set(parameters.get("properties", {})) == set(input_schema.get("properties", {}))


def test_a_root_that_is_not_an_object_is_refused_at_bind() -> None:
    with pytest.raises(TaiValidationError, match="probe"):
        mcp_tool_to_func(
            server_config(), remote_tool({"type": "array", "items": {"type": "string"}}), name="probe", module="mod"
        )


# -- the call's span ----------------------------------------------------------


@pytest.fixture
def backend() -> Iterator[RecordingMonitoring]:
    reset_monitoring()
    backend = RecordingMonitoring()
    init_monitoring(backend)
    yield backend
    reset_monitoring()


# A tool whose wire arguments differ from the caller's: a numeric string is coerced to the
# declared integer, and an argument passed at its declared default stays off the wire.
_COERCING_TOOL = {
    "type": "object",
    "properties": {
        "count": {"type": "integer"},
        "size": {"type": "integer", "default": 3},
        "options": {"type": "object"},
    },
    "required": ["count"],
}


def test_the_call_span_records_the_arguments_as_sent(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    _call(remote_tool(_COERCING_TOOL), client, count="5", size=3, options={"k": "v"})

    (sent,) = client.sent
    assert sent == {"count": 5, "options": {"k": "v"}}
    (span,) = backend.writer.spans
    assert span["name"] == "mcp-call:probe"
    assert span["kind"] is SpanKind.TOOL
    assert span["input"] == sent
    assert span["span"].updates[-1]["output"] == {"done": True}
    assert span["span"].updates[-1]["level"] is None


def test_the_call_span_through_run_tool_records_every_key_sent(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    client = WireClient(tool_result())
    asyncio.run(_through_run_tool(_OPEN, client, {"a": "x", "k": 1}))

    (span,) = [s for s in backend.writer.spans if s["name"] == "mcp-call:probe"]
    assert span["input"] == client.sent[0] == {"a": "x", "k": 1}


def test_an_error_result_marks_the_call_span(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = "trace-1"
    _call(remote_tool(_COERCING_TOOL), WireClient(tool_result("upstream failed", is_error=True)), count=1)

    (span,) = backend.writer.spans
    assert span["input"] == {"count": 1}
    assert span["span"].updates[-1]["level"] is MonitoringLevel.ERROR
    assert "upstream failed" in span["span"].updates[-1]["status_message"]


def test_a_raised_dispatch_failure_marks_the_call_span(backend: RecordingMonitoring) -> None:
    # A failure that is not a remote-call failure propagates out of the adapter.
    backend.writer.active_trace_id = "trace-1"

    async def _fails(*args: Any) -> Any:
        raise RuntimeError("local misconfiguration")

    with (
        patch("tai42_skeleton.tools.adapters.mcp_tool_to_func._dispatch_with_reconnect", new=_fails),
        pytest.raises(RuntimeError, match="local misconfiguration"),
    ):
        _call(remote_tool(_COERCING_TOOL), WireClient(tool_result()), count=1)

    (span,) = backend.writer.spans
    assert span["span"].updates[-1]["level"] is MonitoringLevel.ERROR
    assert span["span"].updates[-1]["status_message"] == "local misconfiguration"


def test_no_span_is_opened_outside_a_trace(backend: RecordingMonitoring) -> None:
    backend.writer.active_trace_id = None
    client = WireClient(tool_result())
    _call(remote_tool(_COERCING_TOOL), client, count=1)

    assert client.sent == [{"count": 1}]
    assert backend.writer.spans == []


def test_a_python_name_and_its_wire_name_together_are_refused_before_sending() -> None:
    input_schema = {"type": "object", "properties": {"a-b": {"type": "string"}}}
    client = WireClient(tool_result())
    with pytest.raises(TaiValidationError, match=r"'a_b' and 'a-b' both name the argument 'a-b'"):
        asyncio.run(_through_run_tool(input_schema, client, {"a_b": "x", "a-b": "y"}))
    assert client.sent == []
