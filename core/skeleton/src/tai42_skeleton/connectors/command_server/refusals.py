"""The one refusal a call or a listing of a command server answers with."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from fastmcp.exceptions import ToolError
from tai42_contract.errors import OperationError, error_kind
from tai42_contract.ownership import HeldNameGoneError
from tai42_contract.sandbox import SandboxRefusedError


class CommandServerRefusedError(ToolError):
    """A command server was not started or not asked: the text says why, to whoever asked.

    A tool error, so its text is a caller's even where error details are masked. Raised from the refusal,
    whose kind it has: a door answers with the refusal's status, or its kind's where it has none.
    """

    def __init__(self, refusal: Exception) -> None:
        """Take the text and the kind of ``refusal``."""
        super().__init__(str(refusal))
        self.__tai_error_kind__ = error_kind(refusal)


@contextmanager
def refusals_told() -> Iterator[None]:
    """Raise whatever refuses the body as :class:`CommandServerRefusedError`; a failure is raised as it is."""
    try:
        yield
    except (OperationError, HeldNameGoneError, SandboxRefusedError) as exc:
        raise CommandServerRefusedError(exc) from exc
