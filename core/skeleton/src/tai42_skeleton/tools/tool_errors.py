"""A tool's refusal, its body's or its output stage's, as the tool error of its words: raised so, read so at a door."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from fastmcp.exceptions import ToolError
from tai42_contract.errors import OperationError
from tai42_contract.presets import PresetOutputStage
from tai42_kit.presets import PresetOutputError, run_output_stage

__all__ = ["refusals_as_tool_errors", "staged_value", "tool_error_words"]


@contextmanager
def refusals_as_tool_errors() -> Iterator[None]:
    """Raise an operation's refusal inside the block as the tool error of its words, its status left behind."""
    try:
        yield
    except OperationError as exc:
        raise ToolError(exc.message) from exc


async def staged_value(stage: PresetOutputStage, value: Any, *, carries_secret: bool = False) -> Any:
    """``value`` with a preset's output ``stage`` applied; its refusal is the tool error of its words, nothing chained.

    ``carries_secret`` says ``value`` shows a secret no wrapper in it marks.
    """
    try:
        return await run_output_stage(stage, value, carries_secret=carries_secret)
    except PresetOutputError as exc:
        words = str(exc)
    raise ToolError(words)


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
