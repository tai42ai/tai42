"""``owner_transfers``: one row per administrator's one-record transfer, and the hold its worker keeps on it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from tai42_contract.access_control.models import PrincipalKind

from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.ownership.holds import LAPSED, LEASE_AHEAD, lease_seconds

_COLUMNS: Final = (
    "id, kind, name, former_owner, former_owner_name, former_owner_kind, owner, owner_name, "
    "transferred_by, transferred_by_name, transferred_at"
)

_INSERT_SQL: Final = (
    f"INSERT INTO owner_transfers ({_COLUMNS}, holder, lease_until) "  # noqa: S608 -- constant fragment
    "VALUES (%(id)s, %(kind)s, %(name)s, %(former_owner)s, %(former_owner_name)s, %(former_owner_kind)s, "
    "%(owner)s, %(owner_name)s, %(transferred_by)s, %(transferred_by_name)s, %(transferred_at)s, "
    f"%(holder)s, {LEASE_AHEAD})"
)

_TOLD_SQL: Final = "UPDATE owner_transfers SET told_at = now(), holder = NULL WHERE id = %(id)s AND holder = %(holder)s"

_TAKE_UNTOLD_SQL: Final = (
    f"UPDATE owner_transfers SET holder = %(holder)s, lease_until = {LEASE_AHEAD} "  # noqa: S608 -- constant fragment
    "WHERE id IN (SELECT id FROM owner_transfers "
    f"WHERE told_at IS NULL AND {LAPSED} ORDER BY transferred_at FOR UPDATE SKIP LOCKED) "
    f"RETURNING {_COLUMNS}"
)


@dataclass(frozen=True, slots=True)
class TransferRow:
    """One transfer as it landed: the three principals' names and the former owner's kind as they stood."""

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
    )


async def insert_transfer_on(conn: Any, row: TransferRow, holder: str) -> None:
    """Write ``row`` on ``conn``'s transaction, held by ``holder`` one lease ahead."""
    params = {field: getattr(row, field) for field in TransferRow.__dataclass_fields__}
    async with conn.cursor() as cursor:
        await cursor.execute(_INSERT_SQL, {**params, "holder": holder, "lease": lease_seconds()})


async def mark_transfer_told(row_id: str, holder: str) -> bool:
    """Set ``told_at`` and release the hold, fenced by ``holder``; ``False`` where the hold is another's."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_TOLD_SQL, {"id": row_id, "holder": holder})
        return bool(cursor.rowcount == 1)


async def take_untold_transfers(holder: str) -> list[TransferRow]:
    """Take the hold of every row not yet told whose hold has lapsed, oldest first."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(_TAKE_UNTOLD_SQL, {"holder": holder, "lease": lease_seconds()})
        rows = [_row(values) for values in await cursor.fetchall()]
    return sorted(rows, key=lambda row: row.transferred_at)


__all__ = ["TransferRow", "insert_transfer_on", "mark_transfer_told", "take_untold_transfers"]
