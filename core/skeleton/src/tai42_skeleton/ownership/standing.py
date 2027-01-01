"""The owned write's owner-standing read: a request's write of an owned record is refused for an ended owner."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from tai42_contract.access_control import acting_principal
from tai42_contract.ownership import OwnedKind, OwnerEndedError, OwnerUnboundError

from tai42_skeleton.access_control.deployment import DEPLOYMENT_PRINCIPAL
from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import access_control_store

if TYPE_CHECKING:
    from tai42_skeleton.access_control.principals_mixin import SharedPrincipalGuard


def refuse_ended_owners(kind: OwnedKind, owners: Collection[str], principals: Mapping[str, dict[str, Any]]) -> None:
    """Raise :class:`~tai42_contract.ownership.OwnerEndedError` for the first of ``owners`` in id order that has ended.

    ``principals`` holds the rows read under the share; an owner whose row is absent or disabled has ended.
    """
    for owner in sorted(owners):
        principal = principals.get(owner)
        if principal is None or principal["disabled"]:
            raise OwnerEndedError(kind, owner)


def owners_have_standing() -> bool:
    """Whether an owner's standing is read at its write: with access control off the one principal never ends."""
    return access_control_settings().enable


async def read_owners_standing(
    share: SharedPrincipalGuard, kind: OwnedKind, owners: Collection[str], *, others: Collection[str] = ()
) -> dict[str, dict[str, Any]]:
    """The rows of ``owners`` and ``others`` read under ``share``, once no owner of ``kind``'s records has ended.

    Raises :class:`~tai42_contract.ownership.OwnerEndedError` as :func:`refuse_ended_owners` does.
    """
    principals = await share.read_principals({*owners, *others})
    refuse_ended_owners(kind, owners, principals)
    return principals


@asynccontextmanager
async def owned_writes(kind: OwnedKind, owners: Collection[str | None]) -> AsyncIterator[SharedPrincipalGuard | None]:
    """Run the ``async with`` body — a request's write of ``kind`` records owned by ``owners`` — under their standing.

    One transaction of the principal guard's pool under one share of the guard's lock,
    every owner's row read in it in one query, held through the body, so a principal's end waits
    for a write that read its standing before it, and a write that starts after the end began
    reads the ended standing; the records' store writes are made inside the body, each on its
    own store's connection, never on the share's. With access control off nothing is read:
    the one principal has no row and never ends. Yields the share, ``None`` with access control off.

    Raises :class:`~tai42_contract.ownership.OwnerUnboundError` for an empty owner, before any
    read, and :class:`~tai42_contract.ownership.OwnerEndedError` for the first owner in id order
    whose row is absent or disabled, the body never entered.
    """
    named: set[str] = set()
    for owner in owners:
        if not owner:
            raise OwnerUnboundError(kind)
        named.add(owner)
    if not owners_have_standing():
        yield None
        return
    async with access_control_store().shared_guard_txn(()) as share:
        await read_owners_standing(share, kind, named)
        yield share


def creating_owner(kind: OwnedKind) -> str:
    """The owner a request's create of a ``kind`` record stamps, :func:`acting_owner`'s.

    Raises :class:`~tai42_contract.ownership.OwnerUnboundError` when no principal acts.
    """
    owner = acting_owner()
    if not owner:
        raise OwnerUnboundError(kind)
    return owner


def acting_owner() -> str | None:
    """The principal a request owns by: what its create stamps and an administrator's default transfer receives.

    The acting principal (a key's act: its principal); ``None`` when no principal acts. With access
    control off it is the deployment's own principal, the one there is.
    """
    return DEPLOYMENT_PRINCIPAL if not access_control_settings().enable else acting_principal()


@asynccontextmanager
async def owned_create(kind: OwnedKind) -> AsyncIterator[str]:
    """Run the ``async with`` body — a request's create of a ``kind`` record — and yield its owner.

    The owner is :func:`creating_owner`'s, its standing held as :func:`owned_writes` holds it,
    with its refusals.
    """
    owner = creating_owner(kind)
    async with owned_writes(kind, (owner,)):
        yield owner
