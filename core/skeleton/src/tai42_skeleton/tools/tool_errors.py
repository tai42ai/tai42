"""A tool's refusals and failures: how each is raised and how a door reads it."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import fastmcp
from fastmcp.exceptions import ToolError, ValidationError
from tai42_contract.errors import ERROR_KIND_ATTR, ErrorKind, OperationError
from tai42_contract.interactions import CallerAskNoLanding
from tai42_contract.presets import PresetOutputStage
from tai42_contract.tools import UndeclaredPauseError
from tai42_kit.presets import PresetOutputError
from tai42_kit.utils.error_text import error_text

from tai42_skeleton.operations.errors import REFUSAL_ANSWERS_BY_KIND
from tai42_skeleton.tools.output_stages import apply_output_stages
from tai42_skeleton.tools.run_value import ToolResultEncodingError

__all__ = [
    "ToolArgumentsRefusedError",
    "framed_failure_words",
    "is_tool_failure",
    "refusal_words",
    "refusals_as_tool_errors",
    "staged_value",
    "tool_failure_words",
    "typed_answer",
]


class ToolArgumentsRefusedError(ValidationError):
    """A call's arguments its tool's signature does not take, refused before the tool's body runs.

    ``tool_name`` is the tool whose arguments were refused: one a tool's body called may be another than the tool
    its caller asked for.
    """

    def __init__(self, tool_name: str, refusals: str) -> None:
        """Word the refusal of ``tool_name``'s arguments by its ``refusals``, each a field and its rule."""
        super().__init__(f"Error calling tool {tool_name!r}: invalid arguments: {refusals}", log_level=logging.WARNING)
        self.tool_name = tool_name


@contextmanager
def refusals_as_tool_errors() -> Iterator[None]:
    """Raise an operation's refusal inside the block as the tool error of its words, its status left behind."""
    try:
        yield
    except OperationError as exc:
        raise ToolError(exc.message) from exc


def typed_answer(exc: BaseException) -> OperationError | None:
    """The typed error a door answers a run's failure ``exc`` with, its status and body; ``None`` where it is untyped.

    It is ``exc`` itself, the operation's refusal a tool error was raised from (:func:`refusals_as_tool_errors`),
    or the answer of the kind a tool error or its cause declares, in the tool error's words. A cause of a builtin
    class declares none: a tool's own failure raised as a tool error stays untyped.
    """
    if isinstance(exc, OperationError):
        return exc
    if not isinstance(exc, ToolError):
        return None
    if isinstance(exc.__cause__, OperationError):
        return exc.__cause__
    declared = getattr(exc, ERROR_KIND_ATTR, None) or getattr(exc.__cause__, ERROR_KIND_ATTR, ErrorKind.UNKNOWN)
    answer = REFUSAL_ANSWERS_BY_KIND.get(declared)
    return None if answer is None else answer(str(exc))


async def staged_value(stage: PresetOutputStage, value: Any) -> Any:
    """``value`` with a preset's output ``stage`` applied; its refusal is a tool error of its words, nothing chained."""
    try:
        return await apply_output_stages([stage], value)
    except PresetOutputError as exc:
        words = str(exc)
    raise ToolError(words)


def is_tool_failure(exc: BaseException) -> bool:
    """Whether ``exc``, raised out of a tool's body or met making its answer, is the tool's own failure.

    An undeclared park a dispatch inside the body refused and the ask park seam's refusal of a caller ask
    are not: each ends the run that met it, never as a failure of the tool.
    """
    return not isinstance(exc, (UndeclaredPauseError, CallerAskNoLanding))


def refusal_words(name: str, exc: BaseException) -> str | None:
    """The words a refusal answers its caller in, or ``None`` where ``exc`` is none.

    ``exc`` is the failure of the tool ``name``, its body's or one met making its answer.
    A refusal of ``name``'s own arguments or answer, a platform refusal and a tool error answer their own
    words, a tool error whatever its cause. Any other failure is ``None``: the door frames it.
    """
    if isinstance(exc, (ToolArgumentsRefusedError, ToolResultEncodingError)) and exc.tool_name == name:
        return str(exc)
    if isinstance(exc, OperationError):
        return exc.message
    if isinstance(exc, ToolError):
        return str(exc)
    return None


def tool_failure_words(name: str, exc: BaseException) -> str:
    """The words a model or a client reads of the tool ``name``'s failure ``exc``, a refusal's or the frame.

    The failure is its body's or one met making its answer.
    """
    words = refusal_words(name, exc)
    return words if words is not None else framed_failure_words(name, exc)


def framed_failure_words(name: str, exc: BaseException) -> str:
    """The words a model or a client reads of the tool ``name``'s failure ``exc``, one that is no refusal.

    The failure is its body's or one met making its answer.
    ``exc``'s own text is left out where the deployment masks error details.
    """
    framed = f"Error calling tool {name!r}"
    return framed if fastmcp.settings.mask_error_details else f"{framed}: {error_text(exc)}"
