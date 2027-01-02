"""The kept listing of a managed entry: the server's ``tools/list`` answer, one row per entry title.

The deployment's, carrying no owner and no credential: written by the listing that answered (a
connection's act, or a credential-less listing), replaced by the next, deleted with its connector.
Every worker binds the entry's tools from it with no request to the server. It lives in the
skeleton's Postgres store, the one the fleet shares.

A function given ``conn`` runs in that connection's transaction and leaves the commit to its caller;
without one it runs, and commits, on a pooled connection of its own.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import mcp.types
from psycopg import AsyncConnection, AsyncCursor, sql
from psycopg.types.json import Json
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_configured, component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message
from tai42_skeleton.db.reads import skeleton_reading

type RestoreListingOutcome = Literal["created", "updated", "skipped_existing"]

_COLUMNS = sql.SQL("title, connector_id, tools, listed_at")
_INSERT = sql.SQL("INSERT INTO managed_entry_listings ({columns}) VALUES (%s, %s, %s, %s) ON CONFLICT (title) ").format(
    columns=_COLUMNS
)
_INSERT_ABSENT = sql.SQL("{insert} DO NOTHING").format(insert=_INSERT)
_UPSERT = sql.SQL(
    "{insert} DO UPDATE SET connector_id = EXCLUDED.connector_id, tools = EXCLUDED.tools, "
    "listed_at = EXCLUDED.listed_at"
).format(insert=_INSERT)


class ListingStoreNotConfiguredError(RuntimeError):
    """The kept listings were read or written with no skeleton store configured."""


@dataclass(frozen=True, slots=True)
class KeptListing:
    """One managed entry's kept listing."""

    title: str
    connector_id: str
    tools: list[mcp.types.Tool]
    listed_at: datetime


def listing_store_configured() -> bool:
    """Whether the store that keeps the listings is configured (with none, no connection exists either)."""
    return component_store_configured(SKELETON_COMPONENT)


def _require_configured() -> None:
    if not listing_store_configured():
        raise ListingStoreNotConfiguredError(not_configured_message("managed entry listing store"))


def _pool() -> Any:
    _require_configured()
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


@asynccontextmanager
async def _read_cursor(conn: AsyncConnection[Any] | None) -> AsyncIterator[AsyncCursor[Any]]:
    if conn is None:
        _require_configured()
    async with skeleton_reading(conn) as reading, reading.cursor() as cur:
        yield cur


@asynccontextmanager
async def _write_cursor(conn: AsyncConnection[Any] | None) -> AsyncIterator[AsyncCursor[Any]]:
    if conn is not None:
        async with conn.cursor() as cur:
            yield cur
        return
    async with _pool() as pool, pool.connection() as own, own.transaction(), own.cursor() as cur:
        yield cur


def _listing(row: Sequence[Any]) -> KeptListing:
    title, connector_id, tools, listed_at = row
    return KeptListing(
        title=title,
        connector_id=connector_id,
        tools=[mcp.types.Tool.model_validate(tool) for tool in tools],
        listed_at=listed_at,
    )


def _values(kept: KeptListing) -> tuple[Any, ...]:
    body = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in kept.tools]
    return (kept.title, kept.connector_id, Json(body), kept.listed_at)


async def read_kept_listing(title: str) -> KeptListing | None:
    """The kept listing of the managed entry ``title``, or ``None`` when none is kept."""
    async with _read_cursor(None) as cur:
        await cur.execute(
            sql.SQL("SELECT {columns} FROM managed_entry_listings WHERE title = %s").format(columns=_COLUMNS), (title,)
        )
        row = await cur.fetchone()
    return None if row is None else _listing(row)


async def read_connector_listings(connector_id: str, *, conn: AsyncConnection[Any] | None = None) -> list[KeptListing]:
    """Every kept listing of the connector ``connector_id``, ordered by title."""
    async with _read_cursor(conn) as cur:
        await cur.execute(
            sql.SQL("SELECT {columns} FROM managed_entry_listings WHERE connector_id = %s ORDER BY title").format(
                columns=_COLUMNS
            ),
            (connector_id,),
        )
        return [_listing(row) for row in await cur.fetchall()]


async def read_all_listings(*, conn: AsyncConnection[Any] | None = None) -> list[KeptListing]:
    """Every kept listing of the deployment, ordered by title."""
    async with _read_cursor(conn) as cur:
        await cur.execute(
            sql.SQL("SELECT {columns} FROM managed_entry_listings ORDER BY title").format(columns=_COLUMNS)
        )
        return [_listing(row) for row in await cur.fetchall()]


async def keep_listing(
    title: str, connector_id: str, tools: Sequence[mcp.types.Tool], *, conn: AsyncConnection[Any] | None = None
) -> KeptListing:
    """Keep ``tools`` as the listing of the managed entry ``title``, replacing the one kept."""
    kept = KeptListing(title=title, connector_id=connector_id, tools=list(tools), listed_at=datetime.now(UTC))
    async with _write_cursor(conn) as cur:
        await cur.execute(_UPSERT, _values(kept))
    return kept


async def restore_listings(
    listings: Sequence[KeptListing], *, overwrite: bool, conn: AsyncConnection[Any] | None = None
) -> list[RestoreListingOutcome]:
    """Write ``listings`` back as they were read, ``listed_at`` included; one outcome each, in their order.

    A title that already has a listing is ``skipped_existing``, or replaced (``updated``) under
    ``overwrite``. All are written in one transaction: any database error writes none.
    """
    outcomes: list[RestoreListingOutcome] = []
    async with _write_cursor(conn) as cur:
        for kept in listings:
            values = _values(kept)
            await cur.execute(_INSERT_ABSENT, values)
            if cur.rowcount == 1:
                outcomes.append("created")
            elif overwrite:
                await cur.execute(_UPSERT, values)
                outcomes.append("updated")
            else:
                outcomes.append("skipped_existing")
    return outcomes


async def forget_kept_listings(titles: Sequence[str]) -> int:
    """Delete the kept listings of the managed entries ``titles``; returns how many were deleted."""
    if not titles:
        return 0
    async with _write_cursor(None) as cur:
        await cur.execute("DELETE FROM managed_entry_listings WHERE title = ANY(%s)", (list(titles),))
        return cur.rowcount


async def forget_connector_listings(connector_id: str, *, conn: AsyncConnection[Any] | None = None) -> int:
    """Delete every kept listing of the connector ``connector_id``; returns how many were deleted."""
    async with _write_cursor(conn) as cur:
        await cur.execute("DELETE FROM managed_entry_listings WHERE connector_id = %s", (connector_id,))
        return cur.rowcount
