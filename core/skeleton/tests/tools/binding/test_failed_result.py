"""A body's return is a failed call's result by its type alone."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolResult

from tai42_skeleton.tools.binding.in_process_run import is_failed_result


@pytest.mark.parametrize(
    ("returned", "failed"),
    [
        (ToolResult(content=[], is_error=True), True),
        (ToolResult(content=[], is_error=False), False),
        (CallToolResult(content=[], isError=True), True),
        (CallToolResult(content=[], isError=False), False),
        ({"content": [], "isError": True, "is_error": True}, False),
        (None, False),
    ],
)
def test_only_a_flagged_result_type_is_a_failed_result(returned: Any, failed: bool) -> None:
    assert is_failed_result(returned) is failed
