"""A door declaration held in the registry's committed generation for one test."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from tai42_contract.doors import DoorDeclaration
from tai42_kit.doors import register_door, registrations_kept


@contextmanager
def held_door(declaration: DoorDeclaration) -> Iterator[None]:
    """Register ``declaration`` for the block; the committed doors are those of entry after it."""
    with registrations_kept():
        register_door(declaration)
        yield
