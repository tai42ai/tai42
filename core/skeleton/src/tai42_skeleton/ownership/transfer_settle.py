"""A transfer cut before its landed mark, settled from its record under a lock no rewrite of the record lands under.

The record carries the transfer's receiver and moment where its rewrite landed, so the record alone
says whether the row stands.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from tai42_contract.ownership import OwnedRecord

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.ownership.end_rows import release_pass_claim_on
from tai42_skeleton.ownership.transfer_rows import (
    TransferRow,
    mark_transfer_landed_on,
    unlanded_transfers_on,
)


def transfers_landed(records: Mapping[str, OwnedRecord], rows: Collection[TransferRow]) -> set[str]:
    """The ids of ``rows``, transfers of one kind's records, whose record in ``records`` shows the rewrite."""
    return {
        row.id
        for row in rows
        if (record := records.get(row.name)) is not None
        and (record.owner, record.transferred_at) == (row.owner, row.transferred_at)
    }


async def mark_landed_on(conn: Any, row: TransferRow) -> None:
    """Mark ``row`` landed on ``conn``, its record taken out of what an end of the former owner not done passes."""
    await mark_transfer_landed_on(conn, row.id)
    await release_pass_claim_on(conn, row.former_owner, row.kind, row.name)


async def settle_transfers_on(conn: Any, kind: str, names: Collection[str], records: Mapping[str, OwnedRecord]) -> None:
    """Mark landed every transfer of ``kind``'s records ``names`` whose record in ``records`` shows its rewrite.

    Call it while the caller's transaction holds a lock no rewrite of those records lands under — the
    record lock, or the kind's store's own lock on them — before a write that moves or removes one.
    ``records`` are those of ``names`` as they stand under that lock, a name absent from it gone. The
    rows are read on ``conn``; the marks are committed on a transaction of their own before the return,
    so they stand whatever the caller does after — a body that fails, a worker lost. A row the record
    does not show is left as it is: it may be a transfer in flight, and the completer settles it from
    the record as it stands then.
    """
    rows = await unlanded_transfers_on(conn, kind, names)
    landed = transfers_landed(records, rows)
    if not landed:
        return
    async with skeleton_transaction() as own:
        for row in rows:
            if row.id in landed:
                await mark_landed_on(own, row)


__all__ = ["mark_landed_on", "settle_transfers_on", "transfers_landed"]
