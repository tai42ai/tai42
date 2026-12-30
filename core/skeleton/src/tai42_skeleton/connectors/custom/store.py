"""The custom connectors' rows in the skeleton's Postgres store, the one the fleet shares.

A read given ``conn`` runs in that connection's transaction, and on a pooled connection of its own
without one; a deployment with no skeleton database holds no custom connector. A write runs on its
caller's connection alone and leaves the commit to it, since every act on a record writes more than
its row. Each write sets the row's dates and answers the record as it then stands.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any, Final, LiteralString, cast

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from tai42_contract.connectors.types import CUSTOM_CONNECTOR_KIND, CustomConnectorRecord
from tai42_contract.ownership import RecordOutOfReachError
from tai42_kit.db import component_store_configured

from tai42_skeleton.connectors.custom.record import (
    COLUMNS,
    WRITTEN_COLUMNS,
    CustomConnectorOwnership,
    record_of,
    row_values,
)
from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.operations.errors import ConflictError
from tai42_skeleton.tools.naming import name_taken_refusal

_NAME_INDEX: Final = "custom_connectors_name_unique"

_SELECT: Final = f"SELECT {', '.join(COLUMNS)} FROM custom_connectors"  # noqa: S608 constant columns
_INSERT: Final = (
    f"INSERT INTO custom_connectors ({', '.join(WRITTEN_COLUMNS)}) "  # noqa: S608 constant columns
    f"VALUES ({', '.join(f'%({name})s' for name in WRITTEN_COLUMNS)}) RETURNING {', '.join(COLUMNS)}"
)
_UPDATE: Final = (
    f"UPDATE custom_connectors SET {', '.join(f'{name} = %({name})s' for name in WRITTEN_COLUMNS)}, "  # noqa: S608 constant columns
    f"updated_at = now() WHERE connector_id = %(connector_id)s RETURNING {', '.join(COLUMNS)}"
)


class ConnectorNameTakenError(ConflictError):
    """Another custom connector's record holds the name a write gives."""

    def __init__(self, name: str) -> None:
        """Name the connector that holds ``name``."""
        super().__init__(name_taken_refusal(name, f"connector {name}"))


async def _read(where: str, params: Sequence[Any], conn: AsyncConnection[Any] | None) -> list[CustomConnectorRecord]:
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    statement = cast("LiteralString", f"{_SELECT} {where}ORDER BY connector_id")
    async with skeleton_reading(conn) as reading, reading.cursor(row_factory=dict_row) as cur:
        await cur.execute(statement, params)
        return [record_of(row) for row in await cur.fetchall()]


async def list_custom_connectors(*, conn: AsyncConnection[Any] | None = None) -> list[CustomConnectorRecord]:
    """Every custom connector, in ``connector_id`` order."""
    return await _read("", (), conn)


async def held_connector_names(names: Collection[str]) -> set[str]:
    """Those of ``names`` a custom connector has."""
    if not names or not component_store_configured(SKELETON_COMPONENT):
        return set()
    async with skeleton_reading(None) as reading, reading.cursor() as cur:
        await cur.execute("SELECT name FROM custom_connectors WHERE name = ANY(%s)", (list(names),))
        return {name for (name,) in await cur.fetchall()}


async def custom_connectors_ownership() -> list[tuple[str, CustomConnectorOwnership]]:
    """Every custom connector's id with its ownership fields, in ``connector_id`` order."""
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    async with skeleton_reading(None) as reading, reading.cursor() as cur:
        await cur.execute("SELECT connector_id, ownership FROM custom_connectors ORDER BY connector_id")
        return [
            (connector_id, CustomConnectorOwnership.model_validate(ownership))
            for connector_id, ownership in await cur.fetchall()
        ]


async def read_custom_connector(
    connector_id: str, *, conn: AsyncConnection[Any] | None = None
) -> CustomConnectorRecord | None:
    """The custom connector ``connector_id``, or ``None`` where none stands."""
    return next(iter(await _read("WHERE connector_id = %s ", (connector_id,), conn)), None)


async def _write(conn: AsyncConnection[Any], statement: str, record: CustomConnectorRecord) -> dict[str, Any] | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        try:
            await cur.execute(cast("LiteralString", statement), row_values(record))
        except UniqueViolation as exc:
            if exc.diag.constraint_name != _NAME_INDEX:
                raise
            raise ConnectorNameTakenError(record.name) from exc
        return await cur.fetchone()


async def create_custom_connector(conn: AsyncConnection[Any], record: CustomConnectorRecord) -> CustomConnectorRecord:
    """Store ``record`` as a new row; a name another record holds raises :class:`ConnectorNameTakenError`."""
    row = await _write(conn, _INSERT, record)
    if row is None:
        raise RuntimeError(f"the create of connector {record.connector_id} wrote no row")
    return record_of(row)


async def replace_custom_connector(conn: AsyncConnection[Any], record: CustomConnectorRecord) -> CustomConnectorRecord:
    """Write ``record`` whole over the row of its ``connector_id``, whose ``created_at`` stands.

    A connector no row holds raises :class:`~tai42_contract.ownership.RecordOutOfReachError`, a name another
    record holds :class:`ConnectorNameTakenError`.
    """
    row = await _write(conn, _UPDATE, record)
    if row is None:
        raise RecordOutOfReachError(CUSTOM_CONNECTOR_KIND, record.connector_id)
    return record_of(row)


async def delete_custom_connector(conn: AsyncConnection[Any], connector_id: str) -> bool:
    """Delete the row of the custom connector ``connector_id``; returns whether one stood."""
    async with conn.cursor() as cur:
        await cur.execute("DELETE FROM custom_connectors WHERE connector_id = %s", (connector_id,))
        return cur.rowcount > 0


__all__ = [
    "ConnectorNameTakenError",
    "create_custom_connector",
    "custom_connectors_ownership",
    "delete_custom_connector",
    "held_connector_names",
    "list_custom_connectors",
    "read_custom_connector",
    "replace_custom_connector",
]
