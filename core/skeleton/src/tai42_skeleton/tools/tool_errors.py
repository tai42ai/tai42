"""A tool's refusal, its body's or its output stage's, as the tool error of its words: raised so, read so at a door."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import fastmcp
from fastmcp.exceptions import ToolError
from tai42_contract.errors import OperationError
from tai42_contract.presets import PresetOutputStage
from tai42_kit.presets import PresetOutputError, run_output_stage

from tai42_skeleton.runs.recorded_values import error_text

__all__ = ["framed_failure_words", "refusals_as_tool_errors", "staged_value", "tool_error_words"]


@contextmanager
def refusals_as_tool_errors() -> Iterator[None]:
    """Raise an operation's refusal inside the block as the tool error of its words, its status left behind."""
    try:
        yield
    except OperationError as exc:
        raise ToolError(exc.message) from exc


async def staged_value(stage: PresetOutputStage, value: Any) -> Any:
    """``value`` with a preset's output ``stage`` applied; its refusal is a tool error of its words, nothing chained."""
    try:
        return await run_output_stage(stage, value)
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


def framed_failure_words(name: str, exc: BaseException) -> str:
    """The words a model or a client reads of the failure ``exc`` of ``name``'s body, one that is no refusal.

    ``exc``'s own text is left out where the deployment masks error details.
    """
    framed = f"Error calling tool {name!r}"
    return framed if fastmcp.settings.mask_error_details else f"{framed}: {error_text(exc)}"
