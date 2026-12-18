"""A tool body's refusal as the tool error of its words: raised so in a body, read so at a door."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastmcp.exceptions import ToolError
from tai42_contract.errors import OperationError

__all__ = ["refusals_as_tool_errors", "tool_error_words"]


@contextmanager
def refusals_as_tool_errors() -> Iterator[None]:
    """Raise an operation's refusal inside the block as the tool error of its words, its status left behind."""
    try:
        yield
    except OperationError as exc:
        raise ToolError(exc.message) from exc


def tool_error_words(exc: BaseException) -> str | None:
    """The words a tool body's refusal answers its caller in, or ``None`` where ``exc`` is no refusal.

    A platform refusal the body raised answers the refusal's words; a tool error the body raised answers
    its own words, whatever its cause. Any other failure is ``None``: the door frames it in its own form.
    """
    if isinstance(exc, OperationError):
        return exc.message
    if isinstance(exc, ToolError):
        return str(exc)
    return None
