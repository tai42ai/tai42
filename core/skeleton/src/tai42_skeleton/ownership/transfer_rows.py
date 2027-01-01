"""``owner_transfers``: one row per administrator's one-record transfer, and the hold its worker keeps on it.

A row is written before the record's owner is, and marked landed once the owner is written: one not
marked may or may not have changed its record, which only the record shows.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from psycopg import sql
from tai42_contract.access_control.models import PrincipalKind

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.ownership.holds import lease_seconds
from tai42_skeleton.sessions.lease_terms import LAPSED, LEASE_AHEAD

_COLUMNS: Final = sql.SQL(
    "id, kind, name, former_owner, former_owner_name, former_owner_kind, owner, owner_name, "
    "transferred_by, transferred_by_name, transferred_at, landed_at"
)

_INSERT_SQL: Final = sql.SQL(
    "INSERT INTO owner_transfers ({columns}, holder, lease_until) "
    "VALUES (%(id)s, %(kind)s, %(name)s, %(former_owner)s, %(former_owner_name)s, %(former_owner_kind)s, "
    "%(owner)s, %(owner_name)s, %(transferred_by)s, %(transferred_by_name)s, %(transferred_at)s, %(landed_at)s, "
    "%(holder)s, {lease_ahead})"
).format(columns=_COLUMNS, lease_ahead=LEASE_AHEAD)

# ``told_at IS NULL`` holds of every row not landed; it is what the table's partial index covers;
# ordered by former owner, so two settles lock the former owners' end rows in one order.
_UNLANDED_SQL: Final = sql.SQL(
    "SELECT {columns} FROM owner_transfers "
    "WHERE told_at IS NULL AND landed_at IS NULL AND kind = %(kind)s AND name = ANY(%(names)s) "
    "ORDER BY former_owner"
).format(columns=_COLUMNS)

_READ_SQL: Final = sql.SQL("SELECT {columns} FROM owner_transfers WHERE id = %(id)s").format(columns=_COLUMNS)

# Neither is fenced by the row's holder: the mark is written under the record's lock by its transfer, or by a
# write of the record that shows it landed, and lands twice without harm; the delete under the record's lock
# alone, by the worker or the completer.
_LANDED_SQL: Final = "UPDATE owner_transfers SET landed_at = now() WHERE id = %(id)s"

_DELETE_SQL: Final = "DELETE FROM owner_transfers WHERE id = %(id)s"

_TOLD_SQL: Final = "UPDATE owner_transfers SET told_at = now(), holder = NULL WHERE id = %(id)s AND holder = %(holder)s"

# One row is taken, the oldest not in ``passed``, so a hold is taken only when its row is told.
_TAKE_UNTOLD_SQL: Final = sql.SQL(
    "UPDATE owner_transfers SET holder = %(holder)s, lease_until = {lease_ahead} "
    "WHERE id = (SELECT id FROM owner_transfers "
    "WHERE told_at IS NULL AND NOT (id = ANY(%(passed)s::uuid[])) AND {lapsed} "
    "ORDER BY transferred_at LIMIT 1 FOR UPDATE SKIP LOCKED) "
    "RETURNING {columns}"
).format(columns=_COLUMNS, lease_ahead=LEASE_AHEAD, lapsed=LAPSED)


@dataclass(frozen=True, slots=True)
class TransferRow:
    """One transfer: the three principals' names and the former owner's kind as they stood at its write.

    ``landed_at`` is ``None`` until the record's owner rewrite is known to have landed.
    """

    id: str
    kind: str
    name: str
    former_owner: str
    former_owner_name: str
    former_owner_kind: PrincipalKind
    owner: str
    owner_name: str
    transferred_by: str
    transferred_by_name: str
    transferred_at: datetime
    landed_at: datetime | None


def _row(values: tuple[Any, ...]) -> TransferRow:
    (
        row_id,
        kind,
        name,
        former_owner,
        former_owner_name,
        former_owner_kind,
        owner,
        owner_name,
        transferred_by,
        transferred_by_name,
        transferred_at,
        landed_at,
    ) = values
    return TransferRow(
        id=str(row_id),
        kind=kind,
        name=name,
        former_owner=former_owner,
        former_owner_name=former_owner_name,
        former_owner_kind=cast("PrincipalKind", former_owner_kind),
        owner=owner,
        owner_name=owner_name,
        transferred_by=transferred_by,
        transferred_by_name=transferred_by_name,
        transferred_at=transferred_at,
        landed_at=landed_at,
    )


async def insert_transfer(row: TransferRow, holder: str) -> None:
    """Write ``row`` in its own transaction, committed on return, held by ``holder`` one lease ahead."""
    params = {field: getattr(row, field) for field in TransferRow.__dataclass_fields__}
    async with skeleton_transaction() as conn:
        await conn.execute(_INSERT_SQL, {**params, "holder": holder, "lease": lease_seconds()})


async def unlanded_transfers_on(conn: Any, kind: str, names: Collection[str]) -> list[TransferRow]:
    """The transfers of ``kind``'s records ``names`` not marked landed, read on ``conn``."""
    async with conn.cursor() as cursor:
        await cursor.execute(_UNLANDED_SQL, {"kind": kind, "names": list(names)})
        return [_row(values) for values in await cursor.fetchall()]


async def read_transfer_on(conn: Any, row_id: str) -> TransferRow | None:
    """The transfer ``row_id`` as it stands on ``conn``; ``None`` where its row was deleted."""
    async with conn.cursor() as cursor:
        await cursor.execute(_READ_SQL, {"id": row_id})
        values = await cursor.fetchone()
    return None if values is None else _row(values)


async def mark_transfer_landed_on(conn: Any, row_id: str) -> None:
    """Mark the transfer ``row_id``, whose record shows its rewrite, landed on ``conn``'s transaction."""
    async with conn.cursor() as cursor:
        await cursor.execute(_LANDED_SQL, {"id": row_id})


async def delete_transfer_on(conn: Any, row_id: str) -> None:
    """Delete the transfer ``row_id``, whose record it left as it was, on ``conn``, under its record's lock."""
    async with conn.cursor() as cursor:
        await cursor.execute(_DELETE_SQL, {"id": row_id})


async def mark_transfer_told(row_id: str, holder: str) -> bool:
    """Set ``told_at`` and release the hold, fenced by ``holder``; ``False`` where the hold is another's."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_TOLD_SQL, {"id": row_id, "holder": holder})
        return bool(cursor.rowcount == 1)


async def take_untold_transfer(holder: str, passed: list[str]) -> TransferRow | None:
    """Take the hold of the oldest lapsed row not yet told and not in ``passed``; ``None`` where none is."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_TAKE_UNTOLD_SQL, {"holder": holder, "passed": passed, "lease": lease_seconds()})
        values = await cursor.fetchone()
    return None if values is None else _row(values)


__all__ = [
    "TransferRow",
    "delete_transfer_on",
    "insert_transfer",
    "mark_transfer_landed_on",
    "mark_transfer_told",
    "read_transfer_on",
    "take_untold_transfer",
    "unlanded_transfers_on",
]
