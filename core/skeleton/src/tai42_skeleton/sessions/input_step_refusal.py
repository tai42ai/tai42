"""A session's refusal of the input a step of its shaping left, raised as that step's failure, on every door."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

from tai42_kit.interactions.start_program import StartProgramError

from tai42_skeleton.interactions.media_claims import MediaRefusedError
from tai42_skeleton.operations.errors import BadRequestError
from tai42_skeleton.sessions.input_binding import InputBindingError

if TYPE_CHECKING:
    from collections.abc import Iterator


@contextmanager
def refused_as_start_program_failure() -> Iterator[None]:
    """Raise the session's refusal of the input a start program built as :class:`StartProgramError`."""
    try:
        yield
    except BadRequestError as exc:
        raise StartProgramError(f"start_expr built an input the session does not take: {exc}") from exc


@contextmanager
def refused_as_binding_failure() -> Iterator[None]:
    """Raise the session's refusal of the input a state binding left as :class:`InputBindingError`."""
    try:
        yield
    except BadRequestError as exc:
        raise InputBindingError(f"state binding left an input the session does not take: {exc}") from exc


def step_failure_text(failure: StartProgramError | InputBindingError) -> str:
    """The step's failure as a create answers it: the media refusal's own text where a media refused its input."""
    refusal = failure.__cause__
    return str(refusal) if isinstance(refusal, MediaRefusedError) else str(failure)


__all__ = ["refused_as_binding_failure", "refused_as_start_program_failure", "step_failure_text"]
