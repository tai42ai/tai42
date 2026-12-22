"""The door registry: every door's declaration, keyed by its name, built per generation.

Handle-free so a plugin registers its doors at plain module import, as it does into the identity
and accounts registries. An epoch build stages a fresh generation the build's declarers fill and
promotes it with every other per-generation registry, so a rebuild declares every door again and a
door whose declarer the build no longer runs leaves with the generation it does not join.

A lookup is a dict read in process: no store is touched.
"""

from __future__ import annotations

import logging
from contextlib import AbstractContextManager

from tai42_contract.doors import DoorConflictError, DoorDeclaration, UndeclaredDoorError

from tai42_kit.registry import StagedGeneration

logger = logging.getLogger(__name__)

_DOORS: StagedGeneration[dict[str, DoorDeclaration]] = StagedGeneration(dict)


def register_door(declaration: DoorDeclaration) -> None:
    """Register ``declaration`` into the generation under construction.

    A declaration equal to the one its name holds is the same declaration, held once; a different
    one under a held name raises :class:`DoorConflictError`.
    """
    target = _DOORS.write_target()
    held = target.get(declaration.name)
    if held is not None:
        if held == declaration:
            return
        raise DoorConflictError(declaration.name, held.owner, declaration.owner)
    target[declaration.name] = declaration
    logger.debug("declared door %s (%s)", declaration.name, declaration.owner)


def lookup_door(name: str) -> DoorDeclaration:
    """The declaration under ``name`` in the COMMITTED generation; :class:`UndeclaredDoorError` when absent."""
    return _lookup(_DOORS.committed(), name)


def lookup_door_staged(name: str) -> DoorDeclaration:
    """The declaration under ``name`` in the generation under construction (the build's own read)."""
    return _lookup(_DOORS.write_target(), name)


def _lookup(generation: dict[str, DoorDeclaration], name: str) -> DoorDeclaration:
    declaration = generation.get(name)
    if declaration is None:
        raise UndeclaredDoorError(name)
    return declaration


def declared_doors() -> list[DoorDeclaration]:
    """A name-sorted snapshot of the COMMITTED declarations."""
    committed = _DOORS.committed()
    return [committed[name] for name in sorted(committed)]


def reset_registry() -> None:
    """Clear the generation under construction."""
    _DOORS.write_target().clear()


def registrations_kept() -> AbstractContextManager[None]:
    """Run the block; on exit the committed doors are again those registered on entry."""
    return _DOORS.committed_kept()


def registrations_fresh() -> AbstractContextManager[None]:
    """Run the block on no doors and no staging; on exit those of entry are back."""
    return _DOORS.fresh()


def begin_staging() -> None:
    """Open a fresh staged generation the epoch build declares into."""
    _DOORS.begin()


def commit_staging() -> None:
    """Promote the staged generation in one reference assignment; a no-op when none is open."""
    _DOORS.commit()


def abort_staging() -> None:
    """Drop the staged generation on a failed build; a no-op when none is open."""
    _DOORS.abort()
