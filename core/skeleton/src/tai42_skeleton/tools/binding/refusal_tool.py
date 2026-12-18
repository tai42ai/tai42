"""The FastMCP function tool whose body's platform refusal leaves an MCP call's run as the tool error of its words."""

from typing import Any

from fastmcp.tools.base import ToolResult
from fastmcp.tools.function_tool import FunctionTool

from tai42_skeleton.tools.reveal_gate import inprocess_reveal_gate
from tai42_skeleton.tools.tool_errors import refusals_as_tool_errors


class _RefusalAsToolErrorTool(FunctionTool):
    """A function tool whose MCP call raises a platform refusal its body met as the tool error of the refusal's words.

    Raised inside the run, before FastMCP's ``tools/call`` frames a body's raise, so the MCP caller reads the
    refusal's words, and a tool error the body raised itself passes FastMCP unchanged with its own words. A
    transformed tool over this one (a preset, a branch over a prebuilt tool) runs this run as its parent's. An
    in-process dispatch of a transformed tool (its reveal gate armed) raises the refusal typed, as a plain tool's.
    """

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        if inprocess_reveal_gate.get() is not None:
            return await super().run(arguments)
        with refusals_as_tool_errors():
            return await super().run(arguments)
