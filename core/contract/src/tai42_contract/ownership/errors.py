"""The refusals of the ownership rule, each with its one text."""

from __future__ import annotations

from typing import ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.ownership.kinds import OwnedKind


def no_owner_message(kind: OwnedKind) -> str:
    """The refusal of a record written with no owner."""
    return f"a record of kind {kind.noun.one} has no owner: the acting principal is unbound"


class OwnerUnboundError(OperationError):
    """A record's write has no owner to stamp: no principal is acting."""

    status: ClassVar[int] = 403
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAUTHORIZED

    def __init__(self, kind: OwnedKind) -> None:
        """Refuse a ``kind`` record's write for its missing owner."""
        super().__init__(no_owner_message(kind))


class OwnerEndedError(OperationError):
    """A record's write would leave it owned by a principal that has ended (disabled or removed)."""

    status: ClassVar[int] = 409
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT

    def __init__(self, kind: OwnedKind, owner: str) -> None:
        """Refuse a ``kind`` record's write naming the ended ``owner``."""
        super().__init__(
            f"a record of kind {kind.noun.one} cannot be owned by principal {owner}: the principal has ended"
        )
        self.owner = owner


class RecordOutOfReachError(OperationError):
    """The acting principal may not do the act asked of the record: to them it is not there."""

    status: ClassVar[int] = 404
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND

    def __init__(self, kind: OwnedKind, name: str) -> None:
        """Refuse the act on the ``kind`` record ``name``."""
        super().__init__(f"{kind.noun.one} {name} is not yours or does not exist")


class RecordDisabledError(OperationError):
    """The record is disabled: it is used by nobody and read by its owner alone."""

    status: ClassVar[int] = 409
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT

    def __init__(self, kind: OwnedKind, name: str) -> None:
        """Refuse the act on the disabled ``kind`` record ``name``."""
        super().__init__(f"{kind.noun.one} {name} is disabled")


__all__ = [
    "OwnerEndedError",
    "OwnerUnboundError",
    "RecordDisabledError",
    "RecordOutOfReachError",
    "no_owner_message",
]
