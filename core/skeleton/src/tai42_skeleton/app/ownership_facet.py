"""The app's ownership facet — the ``app.ownership`` namespace (``AppOwnership``).

Forwards to the serving generation's :class:`~tai42_skeleton.ownership.registry.OwnershipRegistry`,
to the one check, :func:`~tai42_skeleton.ownership.check.check_act`, its list helper and the check
of a sharing, :func:`~tai42_skeleton.ownership.check.check_share_with`, to the
hold of a named record and the owner's write of it, :mod:`~tai42_skeleton.ownership.owner_write`, and to the create's
owner-standing read, :func:`~tai42_skeleton.ownership.standing.owned_create`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Literal

from tai42_contract.ownership import (
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    PrincipalId,
    UpsertDecision,
)

from tai42_skeleton.ownership.check import check_act, check_share_with, records_in_reach
from tai42_skeleton.ownership.owner_write import owners_upsert, owners_write, record_held
from tai42_skeleton.ownership.standing import owned_create

if TYPE_CHECKING:
    from tai42_skeleton.app.server import TaiMCP


class OwnershipFacet:
    """``app.ownership`` — owned-kind registration and the one ownership check."""

    __slots__ = ("_app",)

    def __init__(self, app: TaiMCP) -> None:
        """Bind the facet to ``app``."""
        self._app = app

    def register(self, registration: OwnedKindRegistration) -> None:
        """Register an owned kind's store under its kind's key (:meth:`AppOwnership.register`)."""
        self._app._ownership_registry.register(registration)

    def registration(self, key: str) -> OwnedKindRegistration:
        """The registration of the owned kind ``key``; ``KeyError`` when no store registered it."""
        return self._app._ownership_registry.get(key)

    def registrations(self) -> list[OwnedKindRegistration]:
        """Every owned kind's registration, in key order."""
        return self._app._ownership_registry.registrations()

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str) -> None:
        """Assert the acting principal may do ``act`` on ``record`` (:meth:`AppOwnership.check`)."""
        self._app._ownership_registry.get(record.ownership_kind.key)
        await check_act(record, act, name=name)

    async def check_share_with(self, share_with: Sequence[PrincipalId] | Literal["*"] | None) -> None:
        """Assert the acting principal may share with ``share_with`` (:meth:`AppOwnership.check_share_with`)."""
        await check_share_with(share_with)

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]]) -> list[tuple[K, R]]:
        """The pairs among ``keyed`` whose record the principal reads in a list (:meth:`AppOwnership.in_reach`)."""
        return await records_in_reach(keyed)

    @asynccontextmanager
    async def record_held(self, kind: OwnedKind, name: str) -> AsyncIterator[None]:
        """Hold ``kind``'s record ``name`` under its lock for the body (:meth:`AppOwnership.record_held`)."""
        self._app._ownership_registry.get(kind.key)
        async with record_held(kind, name):
            yield

    def owners_write[R: OwnedRecord](
        self, kind: OwnedKind, name: str, act: OwnershipAct, *, read: Callable[[], Awaitable[R]]
    ) -> AbstractAsyncContextManager[R]:
        """Hold the owner's ``act`` on ``kind``'s record ``name`` under its lock (:meth:`AppOwnership.owners_write`)."""
        self._app._ownership_registry.get(kind.key)
        return owners_write(kind, name, act, read=read)

    def owners_upsert[R: OwnedRecord](
        self, kind: OwnedKind, name: str, *, read: Callable[[], Awaitable[R | None]]
    ) -> AbstractAsyncContextManager[UpsertDecision[R]]:
        """Hold a write naming ``kind``'s record ``name`` under its lock (:meth:`AppOwnership.owners_upsert`)."""
        self._app._ownership_registry.get(kind.key)
        return owners_upsert(kind, name, read=read)

    def owned_create(self, kind: OwnedKind) -> AbstractAsyncContextManager[str]:
        """Hold a request's create of a ``kind`` record; yield its owner (:meth:`AppOwnership.owned_create`)."""
        return owned_create(kind)
