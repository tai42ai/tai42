"""The answer of an ownership act that landed whose completion the ownership completer owes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.ownership import OwnedKind

from tai42_skeleton.ownership.end_rows import EndKind


class CompletionOwedError(OperationError):
    """An act that landed whose completion the ownership completer owes — a step not done, or a reader not told."""

    status: ClassVar[int] = 503
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self, landed: str, owed: str, cause: BaseException) -> None:
        """Report what ``landed`` and what is ``owed`` for ``cause``."""
        super().__init__(f"{landed}; {owed}: {str(cause) or type(cause).__name__}")


class FormerOwnerNotToldError(CompletionOwedError):
    """A transfer that landed whose former owner's notification could not be written."""

    def __init__(self, kind: OwnedKind, name: str, receiver: str, cause: BaseException) -> None:
        """Report the ``kind`` record ``name`` now ``receiver``'s, its former owner not told for ``cause``."""
        super().__init__(f"{kind.noun.one} {name} is {receiver}'s now", "its former owner is not yet told", cause)


class PrincipalEndNotToldError(CompletionOwedError):
    """A principal's end that landed whose reader's notification could not be written."""

    def __init__(self, principal: str, ended: EndKind, reader: str, cause: BaseException) -> None:
        """Report ``principal`` ``ended``, its ``reader`` not told for ``cause``."""
        super().__init__(f"principal {principal} was {ended}", f"{reader} is not yet told", cause)


class PrincipalEndNotCompleteError(CompletionOwedError):
    """A principal's end that landed whose step failed, the record not done."""

    def __init__(self, principal: str, ended: EndKind, cause: BaseException) -> None:
        """Report ``principal`` ``ended``, its end's steps stopped by ``cause``."""
        super().__init__(f"principal {principal} was {ended}", "its end is not yet complete", cause)


_held_for_the_door: ContextVar[list[CompletionOwedError] | None] = ContextVar(
    "owed_completion_held_for_the_door", default=None
)


@asynccontextmanager
async def owed_completion_answered_at_the_door() -> AsyncIterator[None]:
    """Run the ``async with`` body — the act a door serves — and answer an owed completion held in it at the exit.

    A body that completes raises the first completion held in it. A body that raises propagates its
    own error and no held completion: the ownership completer completes the act from its record, so
    the answer is correct without it.
    """
    held: list[CompletionOwedError] = []
    token = _held_for_the_door.set(held)
    try:
        yield
    finally:
        _held_for_the_door.reset(token)
    if held:
        raise held[0]


def hold_owed_completion_for_the_door(error: CompletionOwedError) -> None:
    """Hold ``error`` for the door open around the act, which raises it at its exit; raise it where no door is open."""
    held = _held_for_the_door.get()
    if held is None:
        raise error
    held.append(error)


__all__ = [
    "CompletionOwedError",
    "FormerOwnerNotToldError",
    "PrincipalEndNotCompleteError",
    "PrincipalEndNotToldError",
    "hold_owed_completion_for_the_door",
    "owed_completion_answered_at_the_door",
]
