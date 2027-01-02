"""Guarded schema changes driven straight through a store, with no service above them."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from psycopg import AsyncConnection

from tai42_skeleton.states.store.migrations import RecordMigration
from tai42_skeleton.states.store.schema_change import ChangedDeclaration, Decide

from .owned_rows import STATE_OWNERSHIP


async def accept(existing, per_kind, held, records) -> None:
    """A guard decision that refuses nothing."""


async def redeclare(
    store: Any,
    name: str,
    schema: dict[str, Any],
    *,
    description: str = "",
    subject_kinds: tuple[str, ...] = ("thread",),
    retention_days: int | None = None,
    effective_schema: dict[str, Any] | None = None,
    decide: Decide = accept,
    migration: RecordMigration | None = None,
) -> ChangedDeclaration:
    """Store the declaration ``name`` as a guarded change of its schema."""
    effective = schema if effective_schema is None else effective_schema

    async def write_row(conn: AsyncConnection[Any]) -> None:
        await store.upsert_declaration_row(
            name,
            description,
            schema,
            list(subject_kinds),
            "thread",
            retention_days,
            effective_schema=effective,
            conn=conn,
            ownership=STATE_OWNERSHIP,
        )

    return await store.change_declaration_guarded(
        name, effective_schema=effective, decide=decide, write_row=write_row, migration=migration
    )


async def guarded(
    store: Any,
    write: Callable[..., Awaitable[None]] | None,
    state: str,
    *args: Any,
    effective_schema: dict[str, Any],
    conn: AsyncConnection[Any] | None = None,
    **fields: Any,
) -> ChangedDeclaration:
    """Run the attachment writer ``write(state, *args, **fields)`` as the row of a guarded change of ``state``'s schema;
    ``None`` changes the schema alone."""

    async def write_row(joined: AsyncConnection[Any]) -> None:
        assert write is not None
        await write(state, *args, conn=joined, **fields)

    return await store.change_declaration_guarded(
        state, effective_schema=effective_schema, decide=accept, write_row=write_row if write else None, conn=conn
    )
