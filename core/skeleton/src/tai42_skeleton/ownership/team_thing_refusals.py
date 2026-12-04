"""The refusals of the administrator's existence view and its three acts, each with its one text."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.ownership import OwnedKind


class TeamThingOutOfReachError(OperationError):
    """The record is nothing the act reaches: the caller's own, a shared enabled one, or no record."""

    status: ClassVar[int] = 404
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND

    def __init__(self, kind: OwnedKind, name: str) -> None:
        """Refuse the act on the ``kind`` record ``name``."""
        super().__init__(f"{kind.noun.one} {name} is not a team thing the administrator may act on or does not exist")


class UnregisteredTeamKindError(OperationError):
    """A kind key no team-thing kind is registered under."""

    status: ClassVar[int] = 400
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT

    def __init__(self, key: str) -> None:
        """Refuse the key ``key``."""
        super().__init__(f"kind {key} is not a registered team-thing kind")


class PrincipalMissingError(OperationError):
    """A principal id no principal row bears."""

    status: ClassVar[int] = 404
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND

    def __init__(self, principal: str) -> None:
        """Refuse the id ``principal``."""
        super().__init__(f"principal {principal} does not exist")


class NotAPersonError(OperationError):
    """A transfer's receiver that is no person's principal: a service principal or the deployment's own."""

    status: ClassVar[int] = 400
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT

    def __init__(self, principal: str) -> None:
        """Refuse the receiver ``principal``."""
        super().__init__(f"principal {principal} is not a person's")


class AlreadyOwnedError(OperationError):
    """A transfer to the principal that owns the record already: it would change nothing."""

    status: ClassVar[int] = 409
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT

    def __init__(self, kind: OwnedKind, name: str, owner: str) -> None:
        """Refuse the transfer of the ``kind`` record ``name`` to its ``owner``."""
        super().__init__(f"{kind.noun.one} {name} is {owner}'s already")


class FormerOwnerNotToldError(OperationError):
    """A transfer that landed whose former owner's notification could not be written; the completer tells them."""

    status: ClassVar[int] = 503
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAVAILABLE

    def __init__(self, kind: OwnedKind, name: str, receiver: str, cause: BaseException) -> None:
        """Report the ``kind`` record ``name`` now ``receiver``'s, its former owner not told for ``cause``."""
        told = str(cause) or type(cause).__name__
        super().__init__(f"{kind.noun.one} {name} is {receiver}'s now; its former owner is not yet told: {told}")


__all__ = [
    "AlreadyOwnedError",
    "FormerOwnerNotToldError",
    "NotAPersonError",
    "PrincipalMissingError",
    "TeamThingOutOfReachError",
    "UnregisteredTeamKindError",
]
