"""A bound function tool standing in for a registered one."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

from fastmcp.tools.function_tool import FunctionTool


def function_tool_running(fn: Callable[..., Any]) -> MagicMock:
    """A ``FunctionTool`` double whose ``fn`` is ``fn``, with no ``meta`` and an input schema naming no property."""
    tool = MagicMock(spec=FunctionTool)
    tool.fn = fn
    tool.meta = None
    tool.parameters = {}
    return tool
