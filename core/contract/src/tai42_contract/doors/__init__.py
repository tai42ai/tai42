"""Door contract: the declaration every door registers and the registry's errors.

The registry itself lives in the kit (:mod:`tai42_kit.doors`); the contract carries the shape.
"""

from __future__ import annotations

from tai42_contract.doors.errors import (
    DoorConflictError,
    DoorError,
    DoorMayNotStartError,
    MissingDoorContextError,
    UndeclaredDoorError,
)
from tai42_contract.doors.models import DoorDeclaration, DoorIdentity, DoorRunKind, DoorThread

__all__ = [
    "DoorConflictError",
    "DoorDeclaration",
    "DoorError",
    "DoorIdentity",
    "DoorMayNotStartError",
    "DoorRunKind",
    "DoorThread",
    "MissingDoorContextError",
    "UndeclaredDoorError",
]
