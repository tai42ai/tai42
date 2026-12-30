"""The variables' rows in the skeleton's Postgres store, the one the fleet shares.

A secret's text is sealed by the connectors' :mod:`~tai42_skeleton.connectors.oauth.crypto`, the
variable's name its associated data. A record never carries it: the sealed value stands beside it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from psycopg.rows import dict_row
from tai42_contract.variables import Variable
from tai42_kit.clients.impl.postgres import read_connection
from tai42_kit.db import component_store_configured

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.db.owned_rows import owned_rows_pool, ownership_column, remove_owned_rows

_STORE: Final = "variable store"

_COLUMNS: Final = "name, value, secret, ownership, created_at, updated_at"

_INSERT: Final = (
    "INSERT INTO variables (name, value, secret, sealed_value, ownership, created_at, updated_at) "
    "VALUES (%(name)s, %(value)s, %(secret)s, %(sealed_value)s, %(ownership)s, %(created_at)s, %(updated_at)s) "
    "ON CONFLICT (name) DO NOTHING"
)

type RestoreVariableOutcome = Literal["created", "updated", "skipped_existing"]


@dataclass(frozen=True, slots=True)
class StoredVariable:
    """A variable's record with its sealed value: ``None`` on a plain one and on a secret that holds none."""

    record: Variable
    sealed_value: bytes | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class SealedValue:
    """One secret variable's sealed value, ``None`` where it holds none."""

    name: str
    sealed_value: bytes | None = field(repr=False)


def variable_store_configured() -> bool:
    """Whether the database that keeps the variables is configured."""
    return component_store_configured(SKELETON_COMPONENT)


def _record(row: Mapping[str, Any]) -> Variable:
    return Variable.model_validate({**row["ownership"], **row})


def _row(stored: StoredVariable) -> dict[str, Any]:
    variable = stored.record
    return {
        "name": variable.name,
        "value": variable.value,
        "secret": variable.secret,
        "sealed_value": stored.sealed_value,
        "ownership": ownership_column(variable),
        "created_at": variable.created_at,
        "updated_at": variable.updated_at,
    }


async def list_variables() -> list[Variable]:
    """Every variable, in name order; a deployment with no skeleton database holds none."""
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    async with owned_rows_pool(_STORE) as pool, read_connection(pool) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT {_COLUMNS} FROM variables ORDER BY name")  # noqa: S608 -- constant fragment
        return [_record(row) for row in await cur.fetchall()]


async def read_variables(names: Collection[str]) -> dict[str, StoredVariable]:
    """The variables among ``names`` that stand, by name, each with its sealed value, in one read."""
    async with owned_rows_pool(_STORE) as pool, read_connection(pool) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"SELECT {_COLUMNS}, sealed_value FROM variables WHERE name = ANY(%s)",  # noqa: S608 -- constant fragment
            (list(names),),
        )
        return {row["name"]: StoredVariable(_record(row), row["sealed_value"]) for row in await cur.fetchall()}


async def read_every_variable() -> list[StoredVariable]:
    """Every variable with its sealed value, in name order, in one read."""
    async with owned_rows_pool(_STORE) as pool, read_connection(pool) as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT {_COLUMNS}, sealed_value FROM variables ORDER BY name")  # noqa: S608 -- constant fragment
        return [StoredVariable(_record(row), row["sealed_value"]) for row in await cur.fetchall()]


async def create_variable(stored: StoredVariable) -> bool:
    """Store a new variable whole; returns ``False``, nothing written, where one stands under its name."""
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(_INSERT, _row(stored))
        return cur.rowcount > 0


async def write_variable_value(stored: StoredVariable) -> bool:
    """Store the variable's value, plain or sealed, and its ``updated_at``; returns whether the variable stands."""
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE variables SET value = %(value)s, sealed_value = %(sealed_value)s, updated_at = %(updated_at)s "
            "WHERE name = %(name)s",
            _row(stored),
        )
        return cur.rowcount > 0


async def delete_variable(name: str) -> bool:
    """Delete the variable ``name``; returns whether one stood."""
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("DELETE FROM variables WHERE name = %s", (name,))
        return cur.rowcount > 0


async def restore_variables(variables: Sequence[StoredVariable], *, overwrite: bool) -> list[RestoreVariableOutcome]:
    """Write each variable whole, its owner, value and dates as given, in one transaction; returns each one's outcome.

    One that stands under the name is replaced with ``overwrite`` and left as it is without.
    """
    outcomes: list[RestoreVariableOutcome] = []
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
        for stored in variables:
            row = _row(stored)
            await cur.execute(_INSERT, row)
            if cur.rowcount > 0:
                outcomes.append("created")
            elif not overwrite:
                outcomes.append("skipped_existing")
            else:
                await cur.execute(
                    "UPDATE variables SET value = %(value)s, secret = %(secret)s, sealed_value = %(sealed_value)s, "
                    "ownership = %(ownership)s, created_at = %(created_at)s, updated_at = %(updated_at)s "
                    "WHERE name = %(name)s",
                    row,
                )
                outcomes.append("updated")
    return outcomes


async def write_variable_ownership(variable: Variable) -> bool:
    """Store ``variable``'s ownership fields; returns whether the variable stands.

    A write that changes the owner empties a secret's value in the same statement.
    """
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE variables SET ownership = %s, "
            "sealed_value = CASE WHEN ownership->>'owner' = %s THEN sealed_value END WHERE name = %s",
            (ownership_column(variable), variable.owner, variable.name),
        )
        return cur.rowcount > 0


async def remove_variables_of(owner: str, names: Sequence[str]) -> list[str]:
    """Delete each of ``names`` that is ``owner``'s; returns the names no variable stands under after it."""
    return await remove_owned_rows(_STORE, "variables", owner, names)


async def list_sealed_values() -> list[SealedValue]:
    """Every secret variable's sealed value, in name order, those that hold none among them."""
    async with owned_rows_pool(_STORE) as pool, read_connection(pool) as conn, conn.cursor() as cur:
        await cur.execute("SELECT name, sealed_value FROM variables WHERE secret ORDER BY name")
        return [SealedValue(name, sealed) for name, sealed in await cur.fetchall()]


async def rewrite_sealed_value(name: str, sealed_value: bytes, *, expected: bytes) -> bool:
    """Replace the sealed value of ``name`` where it is still ``expected``; returns whether it was replaced."""
    async with owned_rows_pool(_STORE) as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE variables SET sealed_value = %s WHERE name = %s AND sealed_value = %s",
            (sealed_value, name, expected),
        )
        return cur.rowcount > 0


__all__ = [
    "RestoreVariableOutcome",
    "SealedValue",
    "StoredVariable",
    "create_variable",
    "delete_variable",
    "list_sealed_values",
    "list_variables",
    "read_every_variable",
    "read_variables",
    "remove_variables_of",
    "restore_variables",
    "rewrite_sealed_value",
    "variable_store_configured",
    "write_variable_ownership",
    "write_variable_value",
]
