"""A mounted MCP server's answer through every door of its tool: the handle, ``run_tool`` and the MCP edge.

The mount hands its tool's body what it makes of the server's answer. Through the client-tool
handle, on the function branch and through a preset over the tool, an answer holding a media and no
error is the server's MCP content, led by a text block of its structured value where no text block
carries it; an error answer is its whole envelope with its ``isError``; any other answer is the value
``run_tool`` makes of it. Each answer is served with and without the server's ``result`` envelope.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import mcp.types
import pytest
from fastmcp import Client
from pydantic import AnyUrl
from pydantic_core import to_jsonable_python
from tai42_contract.tools import ClientTool

from tai42_skeleton.app.instance import app

from .._fakes.mcp_surface import clean_server
from .._fakes.remote_mcp_tool import WireClient, served

pytestmark = pytest.mark.usefixtures(
    "process_app_bound", clean_server.__name__, "preset_use_admitted", "door_context", "as_the_platform"
)

_INPUT = {"type": "object", "properties": {}}
_PRESET = "mounted_preset"

_TEXT = mcp.types.TextContent(type="text", text='{"a": 1}')
_IMAGE = mcp.types.ImageContent(type="image", data="aW1n", mimeType="image/png")
_AUDIO = mcp.types.AudioContent(type="audio", data="YXVk", mimeType="audio/wav")
_LINK = mcp.types.ResourceLink(type="resource_link", uri=AnyUrl("file:///notes.txt"), name="notes")
_FAILED = mcp.types.TextContent(type="text", text="the call failed")


def _text(text: str) -> mcp.types.TextContent:
    return mcp.types.TextContent(type="text", text=text)


def _wrap_schema(inner: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"result": inner},
        "required": ["result"],
        "x-fastmcp-wrap-result": True,
    }


def _answer(
    content: list[mcp.types.ContentBlock], structured: Any = None, *, enveloped: bool, is_error: bool = False
) -> mcp.types.CallToolResult:
    if structured is not None and enveloped:
        structured = {"result": structured}
    return mcp.types.CallToolResult(content=content, structuredContent=structured, isError=is_error)


def _through_doors(
    answer: mcp.types.CallToolResult,
    body: Callable[[str, dict[str, ClientTool]], Awaitable[Any]],
    *,
    enveloped: bool,
) -> Any:
    """Serve the mounted tool answering ``answer``; run ``body`` over its name and both handles."""
    output_schema = _wrap_schema({}) if enveloped else None

    async def run() -> Any:
        async with served(_INPUT, WireClient(answer), output_schema=output_schema) as name:
            await app.preset_manager.register(_PRESET, name, {}, [], "The mounted tool, through a preset")
            handles = await app.tools.get_client_tools([name, _PRESET])
            return await body(name, {handle.name: handle for handle in handles})

    return asyncio.run(run())


def _handed(answer: mcp.types.CallToolResult, *, enveloped: bool) -> tuple[Any, Any, Any]:
    """What the handle hands on the function branch and through the preset, and ``run_tool``'s value."""

    async def body(name: str, handles: dict[str, ClientTool]) -> tuple[Any, Any, Any]:
        return (
            await handles[name].invoke({}),
            await handles[_PRESET].invoke({}),
            await app.tools.run_tool(name, {}),
        )

    return _through_doors(answer, body, enveloped=enveloped)


_ENVELOPES = pytest.mark.parametrize("enveloped", [False, True], ids=["bare", "enveloped"])


_MEDIA_ANSWERS = [
    ("image", [_IMAGE], None, [_IMAGE], to_jsonable_python(_IMAGE)),
    ("text-beside-audio", [_text('"hi"'), _AUDIO], None, [_text("hi"), _AUDIO], ["hi", to_jsonable_python(_AUDIO)]),
    ("structured-beside-image", [_IMAGE], {"n": 1}, [_text('{"n":1}'), _IMAGE], {"n": 1}),
    ("structured-its-text", [_text('{"n": 1}'), _IMAGE], {"n": 1}, [_text('{"n": 1}'), _IMAGE], {"n": 1}),
]


@pytest.mark.parametrize(
    ("content", "structured", "handed", "value", "enveloped"),
    [
        *[
            pytest.param(*case[1:], enveloped, id=f"{case[0]}-{'enveloped' if enveloped else 'bare'}")
            for case in _MEDIA_ANSWERS
            for enveloped in (False, True)
        ],
        # A server wraps a structured value that is no object in its result envelope.
        pytest.param([_IMAGE], "ok", [_text("ok"), _IMAGE], "ok", True, id="structured-scalar-enveloped"),
    ],
)
def test_an_answer_holding_a_media_is_handed_as_the_servers_content(
    content: list[mcp.types.ContentBlock],
    structured: Any,
    handed: list[mcp.types.ContentBlock],
    value: Any,
    enveloped: bool,
    preset_manager_restored,
):
    by_function, by_preset, run_value = _handed(_answer(content, structured, enveloped=enveloped), enveloped=enveloped)
    assert by_function == handed
    assert by_preset == handed
    assert run_value == value


@_ENVELOPES
@pytest.mark.parametrize(
    ("content", "structured", "value"),
    [
        ([_TEXT], None, {"a": 1}),
        ([_LINK], None, to_jsonable_python(_LINK)),
        ([], {"rows": [1, 2]}, {"rows": [1, 2]}),
        ([_TEXT], {"a": 1}, {"a": 1}),
    ],
    ids=["text", "resource-link", "structured-alone", "structured-beside-text"],
)
def test_an_answer_holding_no_media_is_handed_as_the_value_run_tool_makes(
    content: list[mcp.types.ContentBlock], structured: Any, value: Any, enveloped: bool, preset_manager_restored
):
    by_function, by_preset, run_value = _handed(_answer(content, structured, enveloped=enveloped), enveloped=enveloped)
    assert run_value == value
    assert by_function == value
    assert by_preset == value


@_ENVELOPES
@pytest.mark.parametrize(
    "content", [[_FAILED], [_FAILED, _IMAGE], [_FAILED, _AUDIO]], ids=["alone", "beside-image", "beside-audio"]
)
def test_an_error_answer_is_handed_as_its_whole_envelope(
    content: list[mcp.types.ContentBlock], enveloped: bool, preset_manager_restored
):
    answer = _answer(content, enveloped=enveloped, is_error=True)
    by_function, by_preset, run_value = _handed(answer, enveloped=enveloped)
    envelope = to_jsonable_python(answer)
    assert envelope["isError"] is True
    assert by_function == envelope
    assert by_preset == envelope
    assert run_value == envelope


@pytest.mark.parametrize(
    ("enveloped", "structured"), [(False, {"n": 1}), (True, {"result": "ok"})], ids=["bare", "enveloped"]
)
def test_the_mcp_edge_hands_the_servers_blocks_led_by_the_structured_value(enveloped: bool, structured: Any):
    answer = mcp.types.CallToolResult(content=[_IMAGE], structuredContent=structured)

    async def body(name: str, _handles: dict[str, ClientTool]) -> Any:
        async with Client(app._fast_mcp) as client:
            return await client.call_tool(name, {})

    async def run() -> Any:
        output_schema = _wrap_schema({}) if enveloped else None
        async with served(_INPUT, WireClient(answer), output_schema=output_schema) as name:
            return await body(name, {})

    result = asyncio.run(run())
    lead = '{"n":1}' if not enveloped else "ok"
    assert result.content == [_text(lead), _IMAGE]
    assert result.structured_content == structured


def test_a_presets_schema_over_a_servers_image_is_answered_with_the_image_and_its_json(preset_manager_restored):
    schema = {"type": "object", "required": ["data"]}

    async def body(name: str, _handles: dict[str, ClientTool]) -> tuple[Any, Any, Any]:
        await app.preset_manager.register("described", name, {}, [], "d", output_schema=schema)
        [handle] = await app.tools.get_client_tools(["described"])
        async with Client(app._fast_mcp) as client:
            wired = await client.call_tool("described", {})
        return await app.tools.run_tool("described", {}), await handle.invoke({}), wired

    value, handed, wired = _through_doors(_answer([_IMAGE], enveloped=False), body, enveloped=False)
    assert value == to_jsonable_python(_IMAGE)
    assert handed == [_IMAGE]
    assert (wired.content, wired.structured_content) == ([_IMAGE], value)
