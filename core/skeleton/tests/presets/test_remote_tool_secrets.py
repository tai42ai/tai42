"""A preset-baked ``!ENV`` reference over a bound remote MCP tool: plain on the wire, masked in the span.

The remote tool's parameters take a marked secret value themselves, so bind leaves the
resolved reference wrapped; the adapter sends its revealed value to the remote server and
records the call's ``mcp-call:<tool>`` span with the mark in place, which the monitoring
encoder writes as the placeholder. A preset over an open remote tool is itself a closed tool.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import meteorjson
import pytest
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from pydantic import ValidationError
from tai42_kit.monitoring import encode_payload

from tai42_skeleton.app.instance import app
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.monitoring import init_monitoring, reset_monitoring
from tai42_skeleton.operations.presets.read import _redacted_fixed_kwargs
from tai42_skeleton.tools.tool_errors import ToolArgumentsRefusedError

from .._fakes.mcp_surface import clean_server
from .._fakes.recording_monitoring import RecordingMonitoring
from .._fakes.remote_mcp_tool import WireClient, served, tool_result
from ..versioning.conftest import FakeVersioningPg

pytestmark = [
    pytest.mark.usefixtures("preset_use_admitted", "door_context", "as_the_platform"),
    pytest.mark.usefixtures(clean_server.__name__),
]


_VAR = "REMOTE_TOOL_SECRET_VAR"
_RESOLVED = "resolved-remote-credential"
_MARKER = f"!ENV ${{{_VAR}}}"

_TYPED_TOKEN = {"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]}
_PERMISSIVE_TOKEN = {"type": "object", "properties": {"token": {}}, "required": ["token"]}
_TOKEN_LIST = {"type": "object", "properties": {"tokens": {"type": "array", "items": {"type": "string"}}}}
_MONITORED = Manifest.model_validate({"extensions_modules": ["tai42_skeleton.extensions.builtin.monitor"]})


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingMonitoring]:
    monkeypatch.setenv(_VAR, _RESOLVED)
    reset_monitoring()
    backend = RecordingMonitoring()
    backend.writer.active_trace_id = "trace-1"
    init_monitoring(backend)
    yield backend
    reset_monitoring()


def _run_preset(
    input_schema: dict[str, Any],
    fixed_kwargs: dict[str, Any],
    client: WireClient,
    *,
    extensions: list[list[str]] | None = None,
    run: str = "baked",
) -> Any:
    async def go() -> Any:
        async with served(input_schema, client, _MONITORED) as base:
            await app.preset_manager.register("baked", base, fixed_kwargs, extensions or [], "Baked")
            return await app.tools.run_tool(run, {})

    return asyncio.run(go())


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """``exc`` and every exception it chains to, each once (a chain may loop back on itself)."""
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is seen for seen in chain):
            continue
        chain.append(current)
        pending.extend((current.__cause__, current.__context__))
    return chain


def _remote_call_input(backend: RecordingMonitoring) -> Any:
    (span,) = [span for span in backend.writer.spans if span["name"] == "mcp-call:probe"]
    return span["input"]


@pytest.mark.parametrize(
    ("input_schema", "fixed_kwargs", "sent", "recorded"),
    [
        pytest.param(_TYPED_TOKEN, {"token": _MARKER}, {"token": _RESOLVED}, {"token": "[secret]"}, id="typed-leaf"),
        pytest.param(
            _PERMISSIVE_TOKEN, {"token": _MARKER}, {"token": _RESOLVED}, {"token": "[secret]"}, id="permissive-leaf"
        ),
        pytest.param(
            _TOKEN_LIST,
            {"tokens": [_MARKER, "plain"]},
            {"tokens": [_RESOLVED, "plain"]},
            {"tokens": ["[secret]", "plain"]},
            id="list-element",
        ),
    ],
)
def test_a_baked_reference_goes_out_plain_and_is_recorded_masked(
    versioning_pg: FakeVersioningPg,
    backend: RecordingMonitoring,
    input_schema: dict[str, Any],
    fixed_kwargs: dict[str, Any],
    sent: dict[str, Any],
    recorded: dict[str, Any],
) -> None:
    client = WireClient(tool_result())
    _run_preset(input_schema, fixed_kwargs, client)

    assert client.sent == [sent]
    recorded_input = _remote_call_input(backend)
    assert meteorjson.loads(encode_payload(recorded_input)) == recorded
    assert _RESOLVED not in encode_payload(recorded_input)


def test_a_baked_reference_through_a_branch_goes_out_plain_and_is_recorded_masked(
    versioning_pg: FakeVersioningPg, backend: RecordingMonitoring
) -> None:
    client = WireClient(tool_result())
    _run_preset(_TYPED_TOKEN, {"token": _MARKER}, client, extensions=[["monitor"]], run="baked_monitor")

    assert client.sent == [{"token": _RESOLVED}]
    assert meteorjson.loads(encode_payload(_remote_call_input(backend))) == {"token": "[secret]"}
    assert all(_RESOLVED not in encode_payload(span["input"]) for span in backend.writer.spans)


def test_a_baked_text_a_remote_tool_marks_beside_a_choice_is_read_masked(versioning_pg: FakeVersioningPg) -> None:
    marked = {"anyOf": [{"type": "string"}, {"type": "null"}], "format": "password"}
    input_schema = {"type": "object", "properties": {"token": marked, "q": {"type": "string"}}}

    async def go() -> dict[str, Any]:
        async with served(input_schema, WireClient(tool_result())) as base:
            return await _redacted_fixed_kwargs("baked", base, {"token": _RESOLVED, "q": "x"})

    assert asyncio.run(go()) == {"token": "[secret]", "q": "x"}


def test_a_preset_over_an_open_remote_tool_is_closed(
    versioning_pg: FakeVersioningPg, backend: RecordingMonitoring
) -> None:
    open_root = {"type": "object", "properties": {"token": {"type": "string"}, "q": {"type": "string"}}}
    client = WireClient(tool_result())

    async def go() -> dict[str, Any]:
        async with served(open_root, client) as base:
            await app.preset_manager.register("baked", base, {"token": _MARKER}, [], "Baked")
            parameters = (await app.tools.get_tool("baked")).parameters
            with pytest.raises(ToolArgumentsRefusedError, match=r": unknown field k$"):
                await app.tools.run_tool("baked", {"q": "x", "k": 1})
            return parameters

    parameters = asyncio.run(go())
    assert parameters.get("additionalProperties") is False
    assert client.sent == []


@pytest.mark.parametrize(
    "token_schema",
    [
        pytest.param({"type": "integer"}, id="declared-type"),
        pytest.param({"type": "string", "maxLength": 3}, id="constraint"),
    ],
)
def test_a_baked_reference_that_fails_its_declared_schema_is_refused_without_its_value(
    versioning_pg: FakeVersioningPg, backend: RecordingMonitoring, token_schema: dict[str, Any]
) -> None:
    input_schema = {"type": "object", "properties": {"token": token_schema}, "required": ["token"]}
    client = WireClient(tool_result())

    # A declared type is refused at the tool's argument validation, a constraint by the adapter.
    with pytest.raises((FastMCPValidationError, ValidationError)) as excinfo:
        _run_preset(input_schema, {"token": _MARKER}, client)

    refusals = _exception_chain(excinfo.value)
    assert "token" in str(excinfo.value)
    assert all(_RESOLVED not in f"{refusal!s} {refusal!r}" for refusal in refusals)
    recorded = [(span["input"], span["metadata"], span["span"].updates) for span in backend.writer.spans]
    assert _RESOLVED not in encode_payload(recorded)
    assert client.sent == []
