"""The answer of an ownership act that landed whose notification could not be written; the completer writes it."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.ownership import OwnedKind

from tai42_skeleton.ownership.end_rows import EndKind


class NotYetToldError(OperationError):
    """An act that landed whose reader's notification could not be written; the ownership completer writes it."""

    status: ClassVar[int] = 503
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self, landed: str, reader: str, cause: BaseException) -> None:
        """Report what ``landed``, its ``reader`` not told for ``cause``."""
        told = str(cause) or type(cause).__name__
        super().__init__(f"{landed}; {reader} is not yet told: {told}")


class FormerOwnerNotToldError(NotYetToldError):
    """A transfer that landed whose former owner's notification could not be written."""

    def __init__(self, kind: OwnedKind, name: str, receiver: str, cause: BaseException) -> None:
        """Report the ``kind`` record ``name`` now ``receiver``'s, its former owner not told for ``cause``."""
        super().__init__(f"{kind.noun.one} {name} is {receiver}'s now", "its former owner", cause)


class PrincipalEndNotToldError(NotYetToldError):
    """A principal's end that landed whose reader's notification could not be written."""

    def __init__(self, principal: str, ended: EndKind, reader: str, cause: BaseException) -> None:
        """Report ``principal`` ``ended``, its ``reader`` not told for ``cause``."""
        super().__init__(f"principal {principal} was {ended}", reader, cause)


__all__ = ["FormerOwnerNotToldError", "NotYetToldError", "PrincipalEndNotToldError"]
