"""A door declaration held in the registry's committed generation for one test."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door
from tai42_kit.doors import registry as door_registry


@contextmanager
def held_door(declaration: DoorDeclaration) -> Iterator[None]:
    """Register ``declaration`` for the block and drop it from the committed generation after."""
    register_door(declaration)
    try:
        yield
    finally:
        door_registry._DOORS.committed().pop(declaration.name, None)  # pyright: ignore[reportPrivateUsage]
