"""The one ownership check: may the acting principal do an act on an owned record.

The acting principal is the bound execution identity's. It acts as the owner of a record it
owns; with access control off the deployment's own principal, the one there is, acts as the
owner of every record, and the platform-internal principal does under either gate. A sharee —
a principal the record is shared with by name or through ``*`` — reads and uses an enabled
record while its role reads the record's feature. A use of a disabled record is refused to
everyone, a read of one to everyone but its owner, and a disabled record leaves a sharee's lists.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from tai42_contract.ownership import (
    SHAREE_ACTS,
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
)

from tai42_skeleton.access_control.feature_reach import readable_feature_tags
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
    if not access_control_settings().enable:
        return _Actor(owns_every_record=True, principal=None)
    return _Actor(owns_every_record=False, principal=identity.principal if identity is not None else None)


async def _role_reads(feature: str) -> bool:
    return feature in await readable_feature_tags({feature})


async def check_act(record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> None:
    """Assert the acting principal may do ``act`` on ``record``, the record named ``name`` under ``feature``.

    Raises :class:`~tai42_contract.ownership.RecordDisabledError` for a use of a disabled record
    and for a sharee's read of one, :class:`~tai42_contract.ownership.RecordOutOfReachError` for
    every other act the principal does not reach.
    """
    kind = record.ownership_kind
    actor = _acting()
    if actor.owns(record):
        if act is OwnershipAct.USE and not record.enabled:
            raise RecordDisabledError(kind, name)
        return
    if act not in SHAREE_ACTS or not actor.is_sharee_of(record) or not await _role_reads(feature):
        raise RecordOutOfReachError(kind, name)
    if not record.enabled:
        raise RecordDisabledError(kind, name)


async def records_in_reach[K, R: OwnedRecord](keyed: Iterable[tuple[K, R]], *, feature: str) -> list[tuple[K, R]]:
    """The ``(key, record)`` pairs among ``keyed`` whose record the principal reads in a list, in their order.

    Its own, and the enabled ones shared with it while its role reads ``feature``; the role is
    read once, and only where a record shared with it is met.
    """
    actor = _acting()
    role_reads: bool | None = None
    reached: list[tuple[K, R]] = []
    for key, record in keyed:
        if actor.owns(record):
            reached.append((key, record))
            continue
        if not record.enabled or not actor.is_sharee_of(record):
            continue
        if role_reads is None:
            role_reads = await _role_reads(feature)
        if role_reads:
            reached.append((key, record))
    return reached
