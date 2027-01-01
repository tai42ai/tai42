"""A failed call's result: which of a tool body's returns is one, and the failure it stands for."""

from __future__ import annotations

from typing import Any, NamedTuple

from fastmcp.tools.base import ToolResult
from mcp.types import CallToolResult
from tai42_contract.errors import ErrorKind
from tai42_kit.utils.data.mcp_output_util import extract_tool_error

from tai42_skeleton.connectors.structured_errors import connector_error_payload


class ResultFailure(NamedTuple):
    """The failure an error result stands for: its text and its error kind."""

    text: str
    kind: ErrorKind


def is_failed_result(returned: Any) -> bool:
    """Whether a body's return is a failed call's result: read of the result's type, never of a value's own fields."""
    if isinstance(returned, ToolResult):
        return returned.is_error
    return isinstance(returned, CallToolResult) and returned.isError


def result_failure(returned: Any) -> ResultFailure | None:
    """The failure a body's return stands for; ``None`` where it is no failed call's result.

    A result the platform built carries its message and an ``error_kind``; any other gives its own
    text, of ``unknown`` kind.
    """
    if not is_failed_result(returned):
        return None
    text = extract_tool_error(returned)
    payload = connector_error_payload(text) or {}
    message = payload.get("message")
    kind = next((known for known in ErrorKind if known == payload.get("error_kind")), None)
    if kind is None or not isinstance(message, str):
        return ResultFailure(text, ErrorKind.UNKNOWN)
    return ResultFailure(message, kind)


__all__ = ["ResultFailure", "is_failed_result", "result_failure"]
