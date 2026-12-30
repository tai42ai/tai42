"""The ownership registration of an owned kind whose store reads its records whole.

A kind whose store lists every record and rewrites one record at a time (a key-value store)
registers through :func:`whole_store_registration`: the listing by owner, the existence page and
the records of given names are cut from the records it reads, and the owner rewrite, the
``enabled`` write and the sharing write each rewrite through the store the one record handed to
them. The owner rewrite empties the key the record runs as, the former owner's. A personal kind,
never shared by name, registers no listing by sharee and no sharing write.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Literal, cast

from tai42_contract.ownership import (
    ExistenceQuery,
    LockRecords,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnedRecordRow,
    OwnerRewrite,
    OwnershipLevel,
    RemovedRecords,
)

_SharingWrite = Callable[[str, OwnedRecord, list[str] | Literal["*"] | None], Awaitable[None]]


def whole_store_registration[R: OwnedRecord](
    kind: OwnedKind,
    *,
    read_all: Callable[[], Awaitable[Sequence[tuple[str, R]]]],
    rewrite: Callable[[str, R, R], Awaitable[None]],
    remove_with_owner: Callable[[str, Sequence[str]], Awaitable[Sequence[str]]] | None = None,
    told: Callable[[RemovedRecords, LockRecords], Awaitable[None]] | None = None,
    share_route: str | None = None,
    label: Callable[[R], str] | None = None,
) -> OwnedKindRegistration:
    """The registration of ``kind`` over a store that reads every record (``read_all``) and rewrites one (``rewrite``).

    ``read_all`` answers ``(name, record)`` pairs, ``name`` the key the kind's routes address the
    record by; ``rewrite(name, as_read, new)`` stores ``new`` as the record of that name, where the
    record stored is still ``as_read``, the one the writer was handed. A rewrite of a record no
    longer stored, or no longer as read, raises :class:`~tai42_contract.ownership.RecordOutOfReachError`;
    a store that keeps no tie to the record as read writes by name and ignores ``as_read``.
    ``remove_with_owner``, ``told``, ``share_route`` and ``label`` are the registration's own
    entries, handed on as given.
    """

    async def list_by_owner(owner: str) -> list[OwnedRecordRow]:
        return [
            OwnedRecordRow(name=name, owner=record.owner, enabled=record.enabled)
            for name, record in await read_all()
            if record.owner == owner
        ]

    async def list_for_existence(query: ExistenceQuery) -> list[OwnedRecordRow]:
        return query.page(await read_all())

    async def rewrite_owner(move: OwnerRewrite, record: R) -> None:
        fields = {
            "owner": move.owner,
            "transferred_by": move.transferred_by,
            "transferred_at": move.transferred_at,
            "runs_as": None,
            "runs_as_fingerprint": None,
        }
        await rewrite(move.name, record, record.rewritten(fields))

    async def write_enabled(name: str, record: R, enabled: bool) -> None:
        await rewrite(name, record, record.rewritten({"enabled": enabled}))

    async def list_by_sharee(principal: str) -> list[str]:
        return [name for name, record in await read_all() if record.names_sharee(principal)]

    async def write_sharing(name: str, record: R, share_with: list[str] | Literal["*"] | None) -> None:
        await rewrite(name, record, record.reshared(share_with))

    async def records_named(names: Collection[str]) -> list[tuple[str, R]]:
        asked = set(names)
        return [(name, record) for name, record in await read_all() if name in asked]

    # Every record handed back to the registration is one it answered, an ``R``.
    shared_by_name = kind.level is OwnershipLevel.TEAM
    return OwnedKindRegistration(
        kind=kind,
        list_by_owner=list_by_owner,
        list_for_existence=list_for_existence,
        rewrite_owner=cast("Callable[[OwnerRewrite, OwnedRecord], Awaitable[None]]", rewrite_owner),
        write_enabled=cast("Callable[[str, OwnedRecord, bool], Awaitable[None]]", write_enabled),
        records_named=records_named,
        remove_with_owner=remove_with_owner,
        told=told,
        list_by_sharee=list_by_sharee if shared_by_name else None,
        write_sharing=cast("_SharingWrite", write_sharing) if shared_by_name else None,
        share_route=share_route,
        label=cast("Callable[[OwnedRecord], str] | None", label),
    )
