"""A pydantic refusal of a tool's arguments in the platform's words: each field and its rule, no value of them."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from inspect import Signature
from typing import Any

from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.server.dependencies import without_injected_parameters
from fastmcp.tools.base import Tool
from fastmcp.tools.function_tool import FunctionTool
from fastmcp.tools.tool_transform import TransformedTool
from pydantic import ValidationError
from tai42_kit.model_refusals import refusals_text

from tai42_skeleton.tools.binding.errors import ToolArgumentsRefusedError
from tai42_skeleton.tools.binding.schema import _resolved_signature


def arguments_refused(
    tool_name: str, signature: Signature, arguments: Mapping[str, Any], exc: ValidationError
) -> ToolArgumentsRefusedError:
    """The refusal ``exc`` of ``tool_name``'s ``arguments``, which were validated against ``signature``."""
    return ToolArgumentsRefusedError(tool_name, refusals_text(signature, exc, given=arguments))


def _validated_signature(tool: Tool | None) -> Signature:
    """The signature ``tool``'s own run validates its arguments against: its function's, a transformed tool's base's."""
    while isinstance(tool, TransformedTool):
        tool = tool.parent_tool
    if not isinstance(tool, FunctionTool):
        return Signature()
    return _resolved_signature(without_injected_parameters(tool.fn))


@contextmanager
def wording_refused_arguments(tool_name: str, tool: Tool | None, arguments: Mapping[str, Any]) -> Iterator[None]:
    """Raise the refusal fastmcp's own run of ``tool`` makes of its arguments in the platform's words.

    fastmcp raises that refusal as its own validation error from pydantic's, and a body's pydantic error as it is;
    a refusal already in the platform's words is another call's, made in the body.
    """
    try:
        yield
    except FastMCPValidationError as exc:
        refused = exc.__cause__
        if isinstance(exc, ToolArgumentsRefusedError) or not isinstance(refused, ValidationError):
            raise
        raise arguments_refused(tool_name, _validated_signature(tool), arguments, refused) from refused


__all__ = ["arguments_refused", "wording_refused_arguments"]
