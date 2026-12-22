"""The refusal of a schedule a backend cannot represent."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError


class UnsupportedScheduleError(OperationError):
    """A schedule the backend cannot represent.

    A name its store cannot hold, a cadence it cannot fire, or a next run that is no date.
    """

    status: ClassVar[int] = 400
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT


__all__ = ["UnsupportedScheduleError"]
