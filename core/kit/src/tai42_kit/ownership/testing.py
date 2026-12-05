"""A stand-in for the app's ``ownership`` facet with access control off, for a consumer's tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

from tai42_contract.ownership import (
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
)

__all__ = ["AccessOffOwnership"]


class AccessOffOwnership:
    """The ``ownership`` facet as access control off has it: the one principal owns every record.

    A use of a disabled record is refused; every kind registered is recorded in ``registered`` and
    every check asked in ``checks`` as its act and the record's name.
    """

    def __init__(self) -> None:
        """Start with no kind registered and no check asked."""
        self.registered: list[OwnedKindRegistration] = []
        self.checks: list[tuple[OwnershipAct, str]] = []

    def register(self, registration: OwnedKindRegistration) -> None:
        """Record the registration."""
        self.registered.append(registration)

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> None:
        """Record the check; refuse a use of a disabled record."""
        self.checks.append((act, name))
        if act is OwnershipAct.USE and not record.enabled:
            raise RecordDisabledError(record.ownership_kind, name)

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]], *, feature: str) -> list[tuple[K, R]]:
        """Every record is in reach."""
        return list(keyed)

    @asynccontextmanager
    async def owned_write(self, kind: OwnedKind, owner: str | None) -> AsyncIterator[str | None]:
        """The write is owned by ``owner`` as given."""
        yield owner
