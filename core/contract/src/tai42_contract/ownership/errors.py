"""The refusals of the ownership rule."""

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


class HeldNameGoneError(FileNotFoundError):
    """No record stands under a name a record or a stored text holds; the message says so of the name."""

    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.NOT_FOUND


class RecordDisabledError(OperationError):
    """The record is disabled: it is used by nobody and read by its owner alone."""

    status: ClassVar[int] = 409
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.CONFLICT

    def __init__(self, kind: OwnedKind, name: str) -> None:
        """Refuse the act on the disabled ``kind`` record ``name``."""
        super().__init__(f"{kind.noun.one} {name} is disabled")


class KeySharesWithEveryoneError(OperationError):
    """A key would share a record with the whole deployment: a member does that, signed in."""

    status: ClassVar[int] = 403
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAUTHORIZED

    def __init__(self) -> None:
        """Carry the one refusal text."""
        super().__init__("sharing with everyone is done signed in, not with a key")


class MemberSharesWithEveryoneError(OperationError):
    """A member an administrator turned sharing with everyone off for would share with the whole deployment."""

    status: ClassVar[int] = 403
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.UNAUTHORIZED

    def __init__(self, display_name: str) -> None:
        """Refuse the member shown as ``display_name``."""
        super().__init__(f"{display_name} may not share with everyone")


class UnknownShareeError(OperationError):
    """A share names a principal that does not exist."""

    status: ClassVar[int] = 400
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.BAD_INPUT

    def __init__(self, principal: str) -> None:
        """Refuse the share naming the id ``principal``."""
        super().__init__(f"principal {principal} does not exist")


__all__ = [
    "HeldNameGoneError",
    "KeySharesWithEveryoneError",
    "MemberSharesWithEveryoneError",
    "OwnerEndedError",
    "OwnerUnboundError",
    "RecordDisabledError",
    "RecordOutOfReachError",
    "UnknownShareeError",
    "no_owner_message",
]
