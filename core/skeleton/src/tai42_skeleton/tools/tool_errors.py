"""A tool body's platform refusal as the tool error of its words: raised so in a body, read so at a door."""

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
    """The words a platform refusal the tool body met answers its caller in, or ``None`` where ``exc`` is none.

    A refusal the body raised answers the refusal's words; a tool error the body raised from a refusal
    answers its own words. Any other failure is ``None``: the door frames it in its own form.
    """
    if isinstance(exc, OperationError):
        return exc.message
    if isinstance(exc, ToolError) and isinstance(exc.__cause__, OperationError):
        return str(exc)
    return None
