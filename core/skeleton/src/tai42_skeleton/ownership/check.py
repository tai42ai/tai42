"""The one ownership check: may the acting principal do an act on an owned record.

The acting principal is the bound execution identity's. It acts as the owner of a record it
owns; with access control off the deployment's own principal, the one there is, acts as the
owner of every record, and the platform-internal principal does under either gate. A sharee —
a principal the record is shared with by name or through ``*`` — reads and uses an enabled
record while its role reads the record's feature. A use of a disabled record is refused to
everyone, a read of one to everyone but its owner, and a disabled record leaves a sharee's lists.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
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


def acts_as_every_owner() -> bool:
    """Whether the acting principal acts as the owner of every record: access control off, or the internal principal."""
    return _acting().owns_every_record


async def _role_reads(feature: str) -> bool:
    return feature in await readable_feature_tags({feature})


async def _refusal(
    actor: _Actor, record: OwnedRecord, act: OwnershipAct, role_reads: Callable[[], Awaitable[bool]]
) -> type[RecordDisabledError] | type[RecordOutOfReachError] | None:
    """The refusal of ``actor`` doing ``act`` on ``record``, ``None`` where it may.

    ``role_reads`` is asked only of a sharee.
    """
    if actor.owns(record):
        return RecordDisabledError if act is OwnershipAct.USE and not record.enabled else None
    if act not in SHAREE_ACTS or not actor.is_sharee_of(record) or not await role_reads():
        return RecordOutOfReachError
    return None if record.enabled else RecordDisabledError


def _role_read_once(feature: str) -> Callable[[], Awaitable[bool]]:
    """Whether the role reads ``feature``, read at the first ask and answered from that read after."""
    role: list[bool] = []

    async def role_reads() -> bool:
        if not role:
            role.append(await _role_reads(feature))
        return role[0]

    return role_reads


async def check_act(record: OwnedRecord, act: OwnershipAct, *, name: str, feature: str) -> None:
    """Assert the acting principal may do ``act`` on ``record``, the record named ``name`` under ``feature``.

    Raises :class:`~tai42_contract.ownership.RecordDisabledError` for a use of a disabled record
    and for a sharee's read of one, :class:`~tai42_contract.ownership.RecordOutOfReachError` for
    every other act the principal does not reach.
    """
    await check_acts([(name, record)], act, feature=feature)


async def check_acts(keyed: Iterable[tuple[str, OwnedRecord]], act: OwnershipAct, *, feature: str) -> None:
    """Assert the acting principal may do ``act`` on each ``(name, record)`` of ``keyed``, as :func:`check_act` does.

    The first record refused raises its refusal; the role is read once, and only where a record
    shared with the principal is met.
    """
    actor = _acting()
    role_reads = _role_read_once(feature)
    for name, record in keyed:
        refusal = await _refusal(actor, record, act, role_reads)
        if refusal is not None:
            raise refusal(record.ownership_kind, name)


async def records_permitting[K, R: OwnedRecord](
    keyed: Iterable[tuple[K, R]], act: OwnershipAct, *, feature: str
) -> list[tuple[K, R]]:
    """The ``(key, record)`` pairs among ``keyed`` whose record the principal may do ``act`` on, in their order.

    Decided as :func:`check_act` decides each; the role is read once, and only where a record
    shared with the principal is met.
    """
    actor = _acting()
    role_reads = _role_read_once(feature)
    return [(key, record) for key, record in keyed if await _refusal(actor, record, act, role_reads) is None]


async def records_in_reach[K, R: OwnedRecord](keyed: Iterable[tuple[K, R]], *, feature: str) -> list[tuple[K, R]]:
    """The ``(key, record)`` pairs among ``keyed`` whose record the principal reads in a list, in their order.

    Its own, and the enabled ones shared with it while its role reads ``feature``.
    """
    return await records_permitting(keyed, OwnershipAct.READ, feature=feature)
