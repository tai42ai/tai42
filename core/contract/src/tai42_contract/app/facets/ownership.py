"""``AppOwnership`` — owned-kind registration and the one ownership check (``app.ownership``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Iterable
    from contextlib import AbstractAsyncContextManager

    from tai42_contract.ownership import OwnedKind, OwnedKindRegistration, OwnedRecord, OwnershipAct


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

    def owned_write(self, kind: OwnedKind, owner: str | None) -> AbstractAsyncContextManager[str]:
        """Hold a request's write of a ``kind`` record owned by ``owner`` under the owner's standing; yield the owner.

        The ``async with`` body makes the store write. Raises
        :class:`~tai42_contract.ownership.OwnerUnboundError` for no ``owner`` and
        :class:`~tai42_contract.ownership.OwnerEndedError` for an owner that has ended, the body
        never entered.
        """
        ...

    def owned_create(self, kind: OwnedKind) -> AbstractAsyncContextManager[str]:
        """Hold a request's create of a ``kind`` record; yield its owner, the acting principal.

        The ``async with`` body makes the store write under the owner's standing, as
        :meth:`owned_write` holds it. Raises :class:`~tai42_contract.ownership.OwnerUnboundError`
        when no principal acts.
        """
        ...
