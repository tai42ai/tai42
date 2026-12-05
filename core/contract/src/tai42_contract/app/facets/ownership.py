"""``AppOwnership`` — owned-kind registration and the one ownership check (``app.ownership``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable
    from contextlib import AbstractAsyncContextManager

    from tai42_contract.ownership import (
        OwnedKind,
        OwnedKindRegistration,
        OwnedRecord,
        OwnershipAct,
        UpsertDecision,
    )


@runtime_checkable
class AppOwnership(Protocol):
    """The ownership registry and the one check every owned kind's doors ask (``app.ownership``)."""

    def register(self, registration: OwnedKindRegistration) -> None:
        """Register an owned kind's store; a key registered already raises ``ValueError``.

        A plugin registers its kind when its module is imported, as a channel registers.
        """
        ...

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> None:
        """Assert the acting principal may do ``act`` on ``record``, the record its kind's routes call ``name``.

        ``feature`` is the role-gated feature tag the kind's routes sit under: a sharee reaches
        the record only while the principal's role reads that feature. The record's kind must
        be registered (``KeyError`` otherwise). Raises
        :class:`~tai42_contract.ownership.RecordDisabledError` for a use of a disabled record,
        and for a sharee's read of one; :class:`~tai42_contract.ownership.RecordOutOfReachError`
        for every other act the principal does not reach.
        """
        ...

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]], *, feature: str) -> list[tuple[K, R]]:
        """The ``(key, record)`` pairs among ``keyed`` whose record the principal reads in a list, in their order.

        Its own, and the enabled ones shared with it while its role reads ``feature``.
        """
        ...

    def owners_write[R: OwnedRecord](
        self, kind: OwnedKind, name: str, act: OwnershipAct, *, feature: str, read: Callable[[], Awaitable[R]]
    ) -> AbstractAsyncContextManager[R]:
        """Hold the owner's ``act`` on ``kind``'s record ``name``; yield the record ``read`` answers under its lock.

        The record is read, the one check asked of it (``feature`` as :meth:`check` takes it) and
        its owner's standing read with the record locked against every other writer, and the
        ``async with`` body makes the store write. ``read`` raises for a name no record holds.
        Raises the one check's refusals and :class:`~tai42_contract.ownership.OwnerEndedError` for
        an owner that has ended, the body never entered.
        """
        ...

    def owners_upsert[R: OwnedRecord](
        self, kind: OwnedKind, name: str, *, feature: str, read: Callable[[], Awaitable[R | None]]
    ) -> AbstractAsyncContextManager[UpsertDecision[R]]:
        """Hold a write naming ``kind``'s record ``name``; yield what it decided on the record ``read`` answers.

        ``read`` answers ``None`` for a name no record holds: a create owned by the acting
        principal, under its standing (:class:`~tai42_contract.ownership.OwnerUnboundError` when no
        principal acts). A record: its owner's edit, held as :meth:`owners_write` holds it. The
        yielded :class:`~tai42_contract.ownership.UpsertDecision` carries the owner the write
        stores and the record read under the lock. The ``async with`` body makes the store write.
        """
        ...

    def owned_create(self, kind: OwnedKind) -> AbstractAsyncContextManager[str]:
        """Hold a request's create of a ``kind`` record; yield its owner, the acting principal.

        The ``async with`` body makes the store write under the owner's standing. Raises
        :class:`~tai42_contract.ownership.OwnerUnboundError` when no principal acts and
        :class:`~tai42_contract.ownership.OwnerEndedError` for an owner that has ended, the body
        never entered.
        """
        ...
