"""A tool called over a stack's MCP endpoint and what the call returned: its result, its answer or its refusal, its map,
its scalar text, and a preset's answer read on one worker or through the backend door; and whether a worker serves a
tool, or every worker once it is bound."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastmcp.client.client import CallToolResult

from tai42_e2e.stack import TaiStack
from tai42_e2e.waiting import wait_for_async

#: Bounds a bind an act or a manifest write performs on every worker of a stack.
BIND_DEADLINE = 90.0


async def call_tool(stack: TaiStack, tool: str, arguments: dict[str, Any]) -> Any:
    """The result of calling ``tool`` with ``arguments`` over the stack's default MCP endpoint."""
    async with stack.mcp() as mcp:
        return await mcp.call_tool(tool, arguments)


async def call_as(
    stack: TaiStack, token: str | None, tool: str, arguments: dict[str, Any] | None = None, *, port: int | None = None
) -> CallToolResult:
    """The result of ``tool`` called as the holder of ``token`` (none: no credential), a refusal returned."""
    async with stack.mcp(port=port, auth=token) as mcp:
        return await mcp.call_tool(tool, arguments or {}, raise_on_error=False)


def result_text(result: CallToolResult) -> str:
    """The text content of a tool call's result."""
    return "".join(getattr(part, "text", "") for part in result.content)


def answer_of(result: CallToolResult) -> Any:
    """What a tool answered, which must not be a refusal."""
    assert not result.is_error, f"the tool call failed: {result.content}"
    return result.data if result.data is not None else result.structured_content


def refusal_text(result: CallToolResult) -> str:
    """The text a tool call was refused with."""
    assert result.is_error, f"the tool call succeeded: {result.content}"
    return result_text(result)


def result_map(result: Any) -> dict[str, Any]:
    """The map a tool call returned, from the deserialized ``data`` or the ``{"result": …}`` envelope."""
    if isinstance(result.data, dict):
        return result.data
    content = result.structured_content
    if isinstance(content, dict) and isinstance(content.get("result"), dict):
        return content["result"]
    if isinstance(content, dict):
        return content
    raise AssertionError(f"the tool call returned no map: {result!r}")


def scalar_text(result: Any) -> str:
    """A tool call's scalar payload as text, from ``data``, the whole structured content or the text content.

    A tool that declares structured output surfaces its value on ``data``; the generic ``run_tool_sync_task`` door has
    no static output schema, so a scalar payload arrives as plain text content instead."""
    if result.data is not None:
        return str(result.data)
    if result.structured_content is not None:
        return str(result.structured_content)
    return result_text(result)


def enveloped_text(result: Any) -> str:
    """A tool call's scalar payload as text, from ``data``, the structured content's ``{"result": …}`` envelope or the
    text content."""
    if result.data is not None:
        return str(result.data)
    if isinstance(result.structured_content, dict) and "result" in result.structured_content:
        return str(result.structured_content["result"])
    return result_text(result)


async def preset_text(stack: TaiStack, port: int, name: str) -> str:
    """The scalar text the preset ``name`` answers, called with no arguments on the worker at ``port``."""
    async with stack.mcp(port=port) as mcp:
        result = await mcp.call_tool(name, {})
    return scalar_text(result)


async def backend_preset_text(stack: TaiStack, name: str) -> str:
    """The scalar text the preset ``name`` answers when the backend worker runs it through ``run_tool_sync_task``."""
    async with stack.mcp() as mcp:
        result = await mcp.call_tool("run_tool_sync_task", {"tool_name": name, "arguments": {}})
    return scalar_text(result)


async def serves_tool(stack: TaiStack, name: str, *, port: int | None = None, token: str | None = None) -> bool:
    """Whether the worker at ``port`` (the stack's default one when ``None``) lists the tool ``name`` to the holder of
    ``token``."""
    async with stack.mcp(port=port, auth=token) as mcp:
        return name in await mcp.tool_names()


async def wait_served(stack: TaiStack, tool: str, *, token: str | None, ports: Sequence[int] | None = None) -> None:
    """Wait until each worker of ``ports``, every one of the stack by default, serves ``tool`` to the holder of
    ``token``."""
    for port in ports or stack.app_ports:

        async def served(port: int = port) -> bool:
            return await serves_tool(stack, tool, port=port, token=token)

        await wait_for_async(served, deadline=BIND_DEADLINE, message=f"{tool} never served on port {port}")


async def serves_preset_text(stack: TaiStack, port: int, name: str, expected: str) -> bool:
    """Whether the worker at ``port`` lists the preset ``name`` and answers ``expected`` when called."""
    if not await serves_tool(stack, name, port=port):
        return False
    return await preset_text(stack, port, name) == expected


__all__ = [
    "BIND_DEADLINE",
    "answer_of",
    "backend_preset_text",
    "call_as",
    "call_tool",
    "enveloped_text",
    "preset_text",
    "refusal_text",
    "result_map",
    "result_text",
    "scalar_text",
    "serves_preset_text",
    "serves_tool",
    "wait_served",
]
