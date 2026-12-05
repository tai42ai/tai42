"""The backend's queued branch as the backend suites drive it: a tool's ``async_task`` branch queued over MCP, and
the queued job's result read back."""

from __future__ import annotations

from typing import Any

from tai42_e2e.stack import TaiStack
from tai42_e2e.tool_calls import call_tool, result_map

# A finished job's result is read within this.
RESULT_TIMEOUT = 60


async def queue_async_task(stack: TaiStack, tool: str, arguments: dict[str, Any]) -> str:
    """Queue ``tool``'s ``async_task`` branch and return the job id."""
    queued = result_map(await call_tool(stack, f"{tool}_async_task", arguments))
    assert queued["status"] == "submitted", queued
    return str(queued["task_id"])


async def task_result(stack: TaiStack, task_id: str) -> Any:
    """The ``backend_task_result`` call's result for ``task_id``, waited for up to ``RESULT_TIMEOUT`` seconds."""
    return await call_tool(stack, "backend_task_result", {"task_id": task_id, "timeout": RESULT_TIMEOUT})
