"""The ownership registration of an owned kind whose store reads its records whole.

A kind whose store lists every record and rewrites one record at a time (a key-value store)
registers through :func:`whole_store_registration`: the listing by owner, the existence page and
the records of given names are cut from the records it reads, and the owner rewrite and the
``enabled`` write are each one record rewritten through the store.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Any

from tai42_contract.ownership import (
    ExistenceQuery,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnedRecordRow,
    OwnerRewrite,
    RecordOutOfReachError,
)


def whole_store_registration[R: OwnedRecord](
    kind: OwnedKind,
    *,
    read_all: Callable[[], Awaitable[Sequence[tuple[str, R]]]],
    rewrite: Callable[[str, R, R], Awaitable[None]],
) -> OwnedKindRegistration:
    """The registration of ``kind`` over a store that reads every record (``read_all``) and rewrites one (``rewrite``).

    ``read_all`` answers ``(name, record)`` pairs, ``name`` the key the kind's routes address the
    record by; ``rewrite(name, as_read, new)`` stores ``new`` as the record of that name, where the
    record stored is still ``as_read``, the one ``read_all`` answered. A rewrite of a record no
    longer stored, or no longer as read, raises :class:`~tai42_contract.ownership.RecordOutOfReachError`;
    a store that keeps no tie to the record as read writes by name and ignores ``as_read``.
    """

    async def rewritten(name: str, fields: dict[str, Any]) -> None:
        for stored_name, record in await read_all():
            if stored_name == name:
                await rewrite(name, record, record.rewritten(fields))
                return
        raise RecordOutOfReachError(kind, name)

    async def list_by_owner(owner: str) -> list[OwnedRecordRow]:
        return [
            OwnedRecordRow(name=name, owner=record.owner, enabled=record.enabled)
            for name, record in await read_all()
            if record.owner == owner
        ]

    async def list_for_existence(query: ExistenceQuery) -> list[OwnedRecordRow]:
        return query.page(await read_all())

    async def rewrite_owner(move: OwnerRewrite) -> None:
        await rewritten(
            move.name,
            {"owner": move.owner, "transferred_by": move.transferred_by, "transferred_at": move.transferred_at},
        )

    async def write_enabled(name: str, enabled: bool) -> None:
        await rewritten(name, {"enabled": enabled})

    async def records_named(names: Collection[str]) -> list[tuple[str, R]]:
        asked = set(names)
        return [(name, record) for name, record in await read_all() if name in asked]

    return OwnedKindRegistration(
        kind=kind,
        list_by_owner=list_by_owner,
        list_for_existence=list_for_existence,
        rewrite_owner=rewrite_owner,
        write_enabled=write_enabled,
        records_named=records_named,
    )
