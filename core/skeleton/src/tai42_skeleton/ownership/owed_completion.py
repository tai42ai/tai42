"""The answer of an act that landed whose completion is still owed, held for the door serving the act."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import ClassVar, Literal

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.ownership import OwnedKind

from tai42_skeleton.ownership.end_rows import EndKind


class CompletionOwedError(OperationError):
    """An act that landed whose completion is still owed; each subclass names what is owed and who finishes it."""

    status: ClassVar[int] = 503
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self, landed: str, owed: str, cause: BaseException) -> None:
        """Report what ``landed`` and what is ``owed`` for ``cause``, chained from ``cause``."""
        super().__init__(f"{landed}; {owed}: {str(cause) or type(cause).__name__}")
        self.__cause__ = cause


class FormerOwnerNotToldError(CompletionOwedError):
    """A transfer that landed whose former owner's notification could not be written.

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


class EnforcementNotRefreshedError(CompletionOwedError):
    """A principal's change that landed whose enforcement refresh failed.

    The enforcement caches follow at their lifetime or the next policy-version bump; the policy's
    version history lacks the change until the principal's policy is written again.
    """

    def __init__(self, principal: str, change: Literal["disabled", "enabled", "removed"], cause: BaseException) -> None:
        """Report ``principal`` ``change``, its enforcement not refreshed for ``cause``."""
        super().__init__(f"principal {principal} was {change}", "its enforcement is not yet refreshed", cause)


class OwnedKeysNotRevokedError(CompletionOwedError):
    """A principal's removal that landed whose owned api keys were not all revoked.

    Every key of a principal with no policy is refused at the gate; a key's records left behind are
    the residue a revoke of that key clears.
    """

    def __init__(self, principal: str, cause: BaseException) -> None:
        """Report ``principal`` removed, its owned keys not all revoked for ``cause``."""
        super().__init__(f"principal {principal} was removed", "its owned keys are not all revoked", cause)


_held_at_the_door: ContextVar[list[CompletionOwedError] | None] = ContextVar(
    "owed_completion_held_for_the_door", default=None
)


@asynccontextmanager
async def owed_completion_answered_at_the_door() -> AsyncIterator[None]:
    """Run the ``async with`` body — the act a door serves — and answer an owed completion held in it at the exit.

    A body that completes raises the first completion held in it, each later one's text added to it
    as a note. A body that raises propagates its own error and no held completion: what is owed is
    finished by its owner, so the answer is correct without it.
    """
    held: list[CompletionOwedError] = []
    token = _held_at_the_door.set(held)
    try:
        yield
    finally:
        _held_at_the_door.reset(token)
    if held:
        first, *later = held
        for error in later:
            first.add_note(str(error))
        raise first


def hold_owed_completion_for_the_door(error: CompletionOwedError) -> None:
    """Hold ``error`` for the door open around the act, which raises it at its exit; raise it where no door is open."""
    held = _held_at_the_door.get()
    if held is None:
        raise error
    held.append(error)


@asynccontextmanager
async def held_for_the_door(owed: Callable[[Exception], CompletionOwedError]) -> AsyncIterator[None]:
    """Run the ``async with`` body — an act's work after it landed — and hold what stops it for the door.

    A :class:`CompletionOwedError` raised in it is held as itself; any other error as ``owed(error)``.
    Each is held for the door open around the act, or raised at once where none is open
    (:func:`hold_owed_completion_for_the_door`).
    """
    try:
        yield
    except CompletionOwedError as error:
        hold_owed_completion_for_the_door(error)
    except Exception as exc:
        hold_owed_completion_for_the_door(owed(exc))


__all__ = [
    "CompletionOwedError",
    "EnforcementNotRefreshedError",
    "FormerOwnerNotToldError",
    "OwnedKeysNotRevokedError",
    "PrincipalEndNotCompleteError",
    "PrincipalEndNotToldError",
    "held_for_the_door",
    "hold_owed_completion_for_the_door",
    "owed_completion_answered_at_the_door",
]
