"""A stand-in for the app's ``ownership`` facet with access control off, for a consumer's tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from typing import Literal, override

from tai42_contract.app.facets import AppOwnership
from tai42_contract.ownership import (
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    PrincipalId,
    RecordDisabledError,
    UpsertDecision,
)

__all__ = ["AccessOffOwnership"]


class AccessOffOwnership(AppOwnership):
    """The ``ownership`` facet as access control off has it: the one principal owns every record.

    A use of a disabled record is refused; every kind registered is recorded in ``registered`` and
    every check asked in ``checks`` as its act and the record's name; whom each share asked names
    is recorded in ``shares``, none refused.
    """

    def __init__(self, acting: PrincipalId = "deployment") -> None:
        """Start with no kind registered and no check asked; ``acting`` owns what a create writes."""
        self.acting = acting
        self.registered: list[OwnedKindRegistration] = []
        self.checks: list[tuple[OwnershipAct, str]] = []
        self.shares: list[Sequence[PrincipalId] | Literal["*"] | None] = []

    def register(self, registration: OwnedKindRegistration) -> None:
        """Record the registration."""
        self.registered.append(registration)

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str) -> None:
        """Record the check; refuse a use of a disabled record."""
        self.checks.append((act, name))
        if act is OwnershipAct.USE and not record.enabled:
            raise RecordDisabledError(record.ownership_kind, name)

    async def check_share_with(self, share_with: Sequence[PrincipalId] | Literal["*"] | None) -> None:
        """Record whom the share names; every sharing is the one principal's to give."""
        self.shares.append(share_with)

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]]) -> list[tuple[K, R]]:
        """Every record is in reach."""
        return list(keyed)

    @override
    @asynccontextmanager
    async def record_held(self, kind: OwnedKind, name: str) -> AsyncIterator[None]:
        """Run the body; nothing is locked."""
        yield

    @override
    @asynccontextmanager
    async def owners_write[R: OwnedRecord](
        self, kind: OwnedKind, name: str, act: OwnershipAct, *, read: Callable[[], Awaitable[R]]
    ) -> AsyncIterator[R]:
        """Yield the record ``read`` answers once the one check passes it for ``act``."""
        record = await read()
        await self.check(record, act, name=name)
        yield record

    @override
    @asynccontextmanager
    async def owners_upsert[R: OwnedRecord](
        self, kind: OwnedKind, name: str, *, read: Callable[[], Awaitable[R | None]]
    ) -> AsyncIterator[UpsertDecision[R]]:
        """Yield the decision: the record ``read`` answers, checked for an edit, or the acting principal's create."""
        record = await read()
        if record is not None:
            await self.check(record, OwnershipAct.EDIT, name=name)
        yield UpsertDecision(owner=self.acting if record is None else record.owner, record=record)

    @override
    @asynccontextmanager
    async def owned_create(self, kind: OwnedKind) -> AsyncIterator[str]:
        """Yield the acting principal, the created record's owner."""
        yield self.acting
