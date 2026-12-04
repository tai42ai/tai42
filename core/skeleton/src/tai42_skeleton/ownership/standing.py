"""The owned write's owner-standing read: a request's write of an owned record is refused for an ended owner."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from typing import Any

from tai42_contract.ownership import OwnedKind, OwnerEndedError, OwnerUnboundError

from tai42_skeleton.access_control.settings import access_control_settings
from tai42_skeleton.access_control.store import access_control_store
from tai42_skeleton.access_control.user import DEPLOYMENT_PRINCIPAL, acting_principal


def refuse_ended_owners(kind: OwnedKind, owners: Collection[str], principals: Mapping[str, dict[str, Any]]) -> None:
    """Raise :class:`~tai42_contract.ownership.OwnerEndedError` for the first of ``owners`` in id order that has ended.

    ``principals`` holds the rows read under the share; an owner whose row is absent or disabled has ended.
    """
    for owner in sorted(owners):
        principal = principals.get(owner)
        if principal is None or principal["disabled"]:
            raise OwnerEndedError(kind, owner)


@asynccontextmanager
async def owned_writes(kind: OwnedKind, owners: Collection[str | None]) -> AsyncIterator[None]:
    """Run the ``async with`` body — a request's write of ``kind`` records owned by ``owners`` — under their standing.

    One transaction of the principal guard's pool under one share of the guard's lock,
    every owner's row read in it in one query, held through the body, so a principal's end waits
    for a write that read its standing before it, and a write that starts after the end began
    reads the ended standing; the records' store writes are made inside the body, each on its
    own store's connection, never on the share's. With access control off nothing is read:
    the one principal has no row and never ends.

    Raises :class:`~tai42_contract.ownership.OwnerUnboundError` for an empty owner, before any
    read, and :class:`~tai42_contract.ownership.OwnerEndedError` for the first owner in id order
    whose row is absent or disabled, the body never entered.
    """
    named: set[str] = set()
    for owner in owners:
        if not owner:
            raise OwnerUnboundError(kind)
        named.add(owner)
    if not access_control_settings().enable:
        yield
        return
    async with access_control_store().principals_under_shared_guard(named) as principals:
        refuse_ended_owners(kind, named, principals)
        yield


@asynccontextmanager
async def owned_write(kind: OwnedKind, owner: str | None) -> AsyncIterator[str]:
    """Run the ``async with`` body — a request's write of a ``kind`` record owned by ``owner`` — and yield the owner.

    The owner's standing is held as :func:`owned_writes` holds it for one owner, with its refusals.
    """
    async with owned_writes(kind, (owner,)):
        assert owner is not None  # noqa: S101 — owned_writes refuses an empty owner before the body
        yield owner


def acting_owner() -> str | None:
    """The principal a request owns by: what its create stamps and an administrator's default transfer receives.

    The acting principal (a key's act: its principal); ``None`` when no principal acts. With access
    control off it is the deployment's own principal, the one there is.
    """
    return DEPLOYMENT_PRINCIPAL if not access_control_settings().enable else acting_principal()


@asynccontextmanager
async def owned_create(kind: OwnedKind) -> AsyncIterator[str]:
    """Run the ``async with`` body — a request's create of a ``kind`` record — and yield its owner.

    The owner is :func:`acting_owner`'s. The owner's standing is held as :func:`owned_write`
    holds it; raises :class:`~tai42_contract.ownership.OwnerUnboundError` when no principal acts.
    """
    async with owned_write(kind, acting_owner()) as owner:
        yield owner
