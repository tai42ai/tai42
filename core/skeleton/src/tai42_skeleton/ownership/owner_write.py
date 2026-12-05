"""The owner's write of a named record: read, decided and written under the record's lock.

The record is read through the door's own read, the one check asked of it and its owner's
standing read under a share of the principal guard's lock with the record locked, and the door's
store write is made inside the block; so the owner's write decides on the record as an
administrator's act or an end's pass left it, and none of them writes the record meanwhile. With
access control off nothing is locked and no standing is read: no act or pass reaches a record
there and the one principal never ends.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from tai42_contract.ownership import OwnedKind, OwnedRecord, OwnershipAct, UpsertDecision

from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard
from tai42_skeleton.ownership.check import check_act
from tai42_skeleton.ownership.record_lock import records_locked_under_share
from tai42_skeleton.ownership.standing import creating_owner, owners_have_standing, read_owners_standing


@asynccontextmanager
async def _record_locked(kind: OwnedKind, name: str) -> AsyncIterator[SharedPrincipalGuard | None]:
    if not owners_have_standing():
        yield None
        return
    async with records_locked_under_share(kind.key, (name,)) as share:
        yield share


@asynccontextmanager
async def owners_write[R: OwnedRecord](
    kind: OwnedKind, name: str, act: OwnershipAct, *, feature: str, read: Callable[[], Awaitable[R]]
) -> AsyncIterator[R]:
    """Run the ``async with`` body — the owner's ``act`` on ``kind``'s record ``name`` — on the record ``read`` answers.

    ``read`` raises for a name no record holds. ``feature`` is the role-gated feature the kind's
    routes sit under. Raises the one check's refusals and
    :class:`~tai42_contract.ownership.OwnerEndedError` for an owner that has ended, the body never
    entered; yields the record as read under the lock.
    """
    async with _record_locked(kind, name) as share:
        record = await read()
        await check_act(record, act, name=name, feature=feature)
        if share is not None:
            await read_owners_standing(share, kind, (record.owner,))
        yield record


@asynccontextmanager
async def owners_upsert[R: OwnedRecord](
    kind: OwnedKind, name: str, *, feature: str, read: Callable[[], Awaitable[R | None]]
) -> AsyncIterator[UpsertDecision[R]]:
    """Run the ``async with`` body — a write naming ``kind``'s record ``name`` — on the record ``read`` answers.

    ``read`` answers ``None`` for a name no record holds: the write is a create, owned by
    :func:`~tai42_skeleton.ownership.standing.creating_owner`. A record: its owner's edit, asked of
    the one check. Raises their refusals and
    :class:`~tai42_contract.ownership.OwnerEndedError` for an owner that has ended, the body never
    entered; yields the owner the write stores and the record as read under the lock, or ``None``.
    """
    async with _record_locked(kind, name) as share:
        record = await read()
        if record is None:
            owner = creating_owner(kind)
        else:
            await check_act(record, OwnershipAct.EDIT, name=name, feature=feature)
            owner = record.owner
        if share is not None:
            await read_owners_standing(share, kind, (owner,))
        yield UpsertDecision(owner=owner, record=record)


__all__ = ["owners_upsert", "owners_write"]
