"""The named answers of an ownership act that landed whose completion is the ownership completer's."""

from __future__ import annotations

from tai42_contract.errors import CompletionOwedError
from tai42_contract.ownership import OwnedKind

from tai42_skeleton.ownership.end_rows import EndKind


class FormerOwnerNotToldError(CompletionOwedError):
    """A transfer that landed whose former owner's notification could not be written, or not recorded as told.

    The ownership completer writes it.
    """

    def __init__(self, kind: OwnedKind, name: str, receiver: str, cause: BaseException) -> None:
        """Report the ``kind`` record ``name`` now ``receiver``'s, its former owner not told for ``cause``."""
        super().__init__(f"{kind.noun.one} {name} is {receiver}'s now", "its former owner is not yet told", cause)


class PrincipalEndNotToldError(CompletionOwedError):
    """A principal's end that landed whose reader's notification could not be written.

    The ownership completer writes it.
    """

    def __init__(self, principal: str, ended: EndKind, reader: str, cause: BaseException) -> None:
        """Report ``principal`` ``ended``, its ``reader`` not told for ``cause``."""
        super().__init__(f"principal {principal} was {ended}", f"{reader} is not yet told", cause)


class PrincipalEndNotCompleteError(CompletionOwedError):
    """A principal's end that landed whose completion stopped — a step, or the notification phase's own work.

    The record is left to the ownership completer, which completes it from where it stopped.
    """

    def __init__(self, principal: str, ended: EndKind, cause: BaseException) -> None:
        """Report ``principal`` ``ended``, its end's steps stopped by ``cause``."""
        super().__init__(f"principal {principal} was {ended}", "its end is not yet complete", cause)


__all__ = [
    "FormerOwnerNotToldError",
    "PrincipalEndNotCompleteError",
    "PrincipalEndNotToldError",
]
