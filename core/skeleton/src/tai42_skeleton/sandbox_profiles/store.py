"""The sandbox profiles' rows in the skeleton's Postgres store, the one the fleet shares."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from psycopg import sql
from psycopg.rows import dict_row
from tai42_contract.sandbox_profiles import SandboxProfile

from tai42_skeleton.db.owned_rows import ownership_column, read_owned_rows, remove_owned_rows, require_owned_rows
from tai42_skeleton.db.reads import skeleton_reading
from tai42_skeleton.db.transactions import skeleton_transaction

_STORE: Final = "sandbox profile store"

#: The columns an edit changes, each a field of the record.
_VALUES: Final = ("description", "network", "cpu", "memory_mb", "disk_class", "idle_seconds")
_WRITTEN: Final = ("name", *_VALUES, "ownership")
_COLUMNS: Final = sql.SQL(", ").join(map(sql.Identifier, (*_WRITTEN, "created_at", "updated_at")))

_LIST: Final = sql.SQL("SELECT {columns} FROM sandbox_profiles ORDER BY name").format(columns=_COLUMNS)
_READ: Final = sql.SQL("SELECT {columns} FROM sandbox_profiles WHERE name = %s").format(columns=_COLUMNS)
_INSERT: Final = sql.SQL("INSERT INTO sandbox_profiles ({written}) VALUES ({values}) ON CONFLICT (name) ").format(
    written=sql.SQL(", ").join(map(sql.Identifier, _WRITTEN)),
    values=sql.SQL(", ").join(map(sql.Placeholder, _WRITTEN)),
)
_CREATE: Final = sql.SQL("{insert}DO NOTHING RETURNING {columns}").format(insert=_INSERT, columns=_COLUMNS)
_REPLACE: Final = sql.SQL("{insert}DO UPDATE SET {assignments}, updated_at = now() RETURNING {columns}").format(
    insert=_INSERT,
    assignments=sql.SQL(", ").join(
        sql.SQL("{column} = EXCLUDED.{column}").format(column=sql.Identifier(column)) for column in _WRITTEN[1:]
    ),
    columns=_COLUMNS,
)


def _record(row: Mapping[str, Any]) -> SandboxProfile:
    return SandboxProfile.model_validate({**row["ownership"], **row})


async def list_profiles() -> list[SandboxProfile]:
    """Every sandbox profile, in name order; a deployment with no skeleton database holds none."""
    return [_record(row) for row in await read_owned_rows(_LIST)]


async def read_profile(name: str) -> SandboxProfile | None:
    """The sandbox profile ``name``, or ``None`` where none stands."""
    require_owned_rows(_STORE)
    async with skeleton_reading(None) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_READ, (name,))
        row = await cur.fetchone()
    return None if row is None else _record(row)


async def _write(cur: Any, statement: sql.Composed, params: Mapping[str, Any]) -> SandboxProfile | None:
    await cur.execute(statement, params)
    row = await cur.fetchone()
    return None if row is None else _record(row)


def _row(profile: SandboxProfile) -> dict[str, Any]:
    return {**profile.model_dump(include={"name", *_VALUES}), "ownership": ownership_column(profile)}


async def create_profile(profile: SandboxProfile) -> SandboxProfile | None:
    """Store ``profile`` as a new row, its dates the store's; ``None``, nothing written, where its name stands."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor(row_factory=dict_row) as cur:
        return await _write(cur, _CREATE, _row(profile))


async def edit_profile(name: str, values: Mapping[str, Any]) -> SandboxProfile | None:
    """Set the fields ``values`` holds of the profile ``name`` and nothing else of it; ``None`` where none stands."""
    changed = [column for column in _VALUES if column in values]
    assigned = sql.Composed(
        [
            sql.SQL("{column} = {value}, ").format(column=sql.Identifier(column), value=sql.Placeholder(column))
            for column in changed
        ]
    )
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor(row_factory=dict_row) as cur:
        return await _write(
            cur,
            sql.SQL(
                "UPDATE sandbox_profiles SET {assigned}updated_at = now() WHERE name = %(name)s RETURNING {columns}"
            ).format(assigned=assigned, columns=_COLUMNS),
            {**{column: values[column] for column in changed}, "name": name},
        )


async def replace_profile(profile: SandboxProfile) -> None:
    """Write ``profile`` whole under its name, over the row that stands there, whose ``created_at`` it keeps."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor(row_factory=dict_row) as cur:
        await _write(cur, _REPLACE, _row(profile))


async def delete_profile(name: str) -> bool:
    """Delete the profile ``name``; returns whether one stood."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor() as cur:
        await cur.execute("DELETE FROM sandbox_profiles WHERE name = %s", (name,))
        return cur.rowcount > 0


async def write_profile_ownership(profile: SandboxProfile) -> bool:
    """Store ``profile``'s ownership fields and nothing else of it; returns whether the profile stands."""
    require_owned_rows(_STORE)
    async with skeleton_transaction() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE sandbox_profiles SET ownership = %s WHERE name = %s", (ownership_column(profile), profile.name)
        )
        return cur.rowcount > 0


async def remove_profiles_of(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each of ``names`` that is ``owner``'s; returns the names no sandbox profile stands under after it."""
    return await remove_owned_rows("sandbox_profiles", owner, names)


__all__ = [
    "create_profile",
    "delete_profile",
    "edit_profile",
    "list_profiles",
    "read_profile",
    "remove_profiles_of",
    "replace_profile",
    "write_profile_ownership",
]
