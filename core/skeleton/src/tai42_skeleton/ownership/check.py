"""The one ownership check: may the acting principal do an act on an owned record.

The acting principal is the bound execution identity's. It acts as the owner of a record it
owns; with access control off the deployment's own principal, the one there is, acts as the
owner of every record, and the platform-internal principal does under either gate. A sharee —
a principal the record is shared with by name or through ``*`` — reads and uses an enabled
record while its role reads the feature of the record's kind. A use of a disabled record is refused to
everyone, a read of one to everyone but its owner, and a disabled record leaves a sharee's lists.
The same check is made of a named principal, whose own role a sharee's act reads.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from functools import partial

from tai42_contract.ownership import (
    SHAREE_ACTS,
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
)

from tai42_skeleton.access_control.feature_reach import principal_readable_feature_tags, readable_feature_tags
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.user import bound_identity


@dataclass(frozen=True, slots=True)
class _Actor:
    """The acting principal as the check reads it: the owner of every record, or one principal (``None``: none)."""

    owns_every_record: bool
    principal: str | None

    def owns(self, record: OwnedRecord) -> bool:
        return self.owns_every_record or (self.principal is not None and self.principal == record.owner)

    def is_sharee_of(self, record: OwnedRecord) -> bool:
        return self.principal is not None and record.is_shared_with(self.principal)


def _acting() -> _Actor:
    identity = bound_identity()
    if identity is not None and identity.is_internal:
        return _Actor(owns_every_record=True, principal=None)
    return _principal_actor(identity.principal if identity is not None else None)


def acts_as_every_owner() -> bool:
    """Whether the acting principal acts as the owner of every record: access control off, or the internal principal."""
    return _acting().owns_every_record


def acting_owns(record: OwnedRecord) -> bool:
    """Whether the acting principal acts as ``record``'s owner: its owner, or the owner of every record."""
    return _acting().owns(record)


def _principal_actor(principal: str | None) -> _Actor:
    """``principal`` as the check reads it: with access control off the one principal, the owner of every record."""
    return _Actor(owns_every_record=not access_control_settings().enable, principal=principal)


class _Check:
    """The one check made of one actor; its role is read once per feature, where a record shared with it is met."""

    def __init__(self, actor: _Actor, readable: Callable[[Collection[str]], Awaitable[frozenset[str]]]) -> None:
        """``readable`` reads which of the tags given ``actor``'s role reads."""
        self._actor = actor
        self._readable = readable
        self._role_reads: dict[str, bool] = {}

    async def _role_read(self, feature: str) -> bool:
        if feature not in self._role_reads:
            self._role_reads[feature] = feature in await self._readable({feature})
        return self._role_reads[feature]

    async def refusal(
        self, record: OwnedRecord, act: OwnershipAct
    ) -> type[RecordDisabledError] | type[RecordOutOfReachError] | None:
        """The refusal of the actor doing ``act`` on ``record``, ``None`` where it may."""
        if self._actor.owns(record):
            return RecordDisabledError if act is OwnershipAct.USE and not record.enabled else None
        if (
            act not in SHAREE_ACTS
            or not self._actor.is_sharee_of(record)
            or not await self._role_read(record.ownership_kind.feature)
        ):
            return RecordOutOfReachError
        return None if record.enabled else RecordDisabledError

    async def raise_first(self, keyed: Iterable[tuple[str, OwnedRecord]], act: OwnershipAct) -> None:
        """Raise the refusal of the first ``(name, record)`` of ``keyed`` the actor may not do ``act`` on."""
        for name, record in keyed:
            refusal = await self.refusal(record, act)
            if refusal is not None:
                raise refusal(record.ownership_kind, name)


def _acting_check() -> _Check:
    return _Check(_acting(), readable_feature_tags)


async def check_act(record: OwnedRecord, act: OwnershipAct, *, name: str) -> None:
    """Assert the acting principal may do ``act`` on ``record``, the record named ``name``.

    Raises :class:`~tai42_contract.ownership.RecordDisabledError` for a use of a disabled record
    and for a sharee's read of one, :class:`~tai42_contract.ownership.RecordOutOfReachError` for
    every other act the principal does not reach.
    """
    await check_acts([(name, record)], act)


async def check_principal_act(principal: str, record: OwnedRecord, act: OwnershipAct, *, name: str) -> None:
    """Assert ``principal`` may do ``act`` on ``record``, as :func:`check_act` decides it for the acting principal.

    ``principal``'s own role is the one a sharee's act reads; with access control off it owns every record.
    """
    check = _Check(_principal_actor(principal), partial(principal_readable_feature_tags, principal))
    await check.raise_first([(name, record)], act)


async def check_acts(keyed: Iterable[tuple[str, OwnedRecord]], act: OwnershipAct) -> None:
    """Assert the acting principal may do ``act`` on each ``(name, record)`` of ``keyed``, as :func:`check_act` does.

    The first record refused raises its refusal; the role is read once per feature, and only where a record
    shared with the principal is met.
    """
    await _acting_check().raise_first(keyed, act)


async def records_permitting[K, R: OwnedRecord](keyed: Iterable[tuple[K, R]], act: OwnershipAct) -> list[tuple[K, R]]:
    """The ``(key, record)`` pairs among ``keyed`` whose record the principal may do ``act`` on, in their order.

    Decided as :func:`check_act` decides each; the role is read once per feature, and only where a record
    shared with the principal is met.
    """
    check = _acting_check()
    return [(key, record) for key, record in keyed if await check.refusal(record, act) is None]


async def records_in_reach[K, R: OwnedRecord](keyed: Iterable[tuple[K, R]]) -> list[tuple[K, R]]:
    """The ``(key, record)`` pairs among ``keyed`` whose record the principal reads in a list, in their order.

    Its own, and the enabled ones shared with it while its role reads the feature of their kind.
    """
    return await records_permitting(keyed, OwnershipAct.READ)
