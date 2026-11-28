"""Errors the door registry and its readers raise.

Each marks a code path that registered or entered a door wrongly — an internal fault, never a
caller's bad input.
"""

from __future__ import annotations

from tai42_contract.errors import ErrorKind


class DoorError(Exception):
    """Base for every door-registry failure."""

    __tai_error_kind__ = ErrorKind.UNKNOWN


class DoorConflictError(DoorError):
    """A declaration differing from the one its name already holds was registered."""

    def __init__(self, name: str, held_owner: str, new_owner: str) -> None:
        """Name the door and both registrants."""
        super().__init__(
            f"door {name!r} is already declared by {held_owner!r} with other fields; {new_owner!r} may not redeclare it"
        )
        self.name = name


class UndeclaredDoorError(DoorError):
    """A door name the registry does not hold was looked up."""

    def __init__(self, name: str) -> None:
        """Name the undeclared door."""
        super().__init__(f"door {name!r} is not declared in the door registry")
        self.name = name


class MissingDoorContextError(DoorError):
    """A write ran under no door context: its code path bypassed the door it entered through."""

    def __init__(self, what: str) -> None:
        """Name what was attempted with no door context."""
        super().__init__(f"{what} ran under no door context")
