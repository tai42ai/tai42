"""The kept listing of a managed entry: the server's ``tools/list`` answer, one row per entry title.

The deployment's, carrying no owner and no credential: written by the listing that answered (a
connection's act, or a credential-less listing), replaced by the next, deleted with the item's
entries at the uninstall. Every worker binds the entry's tools from it with no request to the
server. It lives in the skeleton's Postgres store, the one the fleet shares.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import mcp.types
from psycopg.types.json import Jsonb
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_configured, component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT, not_configured_message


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


def _pool() -> Any:
    if not listing_store_configured():
        raise ListingStoreNotConfiguredError(not_configured_message("managed entry listing store"))
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


async def read_kept_listing(title: str) -> KeptListing | None:
    """The kept listing of the managed entry ``title``, or ``None`` when none is kept."""
    async with _pool() as pool, read_connection(pool) as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT title, connector_id, tools, listed_at FROM managed_entry_listings WHERE title = %s", (title,)
        )
        row = await cur.fetchone()
    if row is None:
        return None
    kept_title, connector_id, tools, listed_at = row
    return KeptListing(
        title=kept_title,
        connector_id=connector_id,
        tools=[mcp.types.Tool.model_validate(tool) for tool in tools],
        listed_at=listed_at,
    )


async def keep_listing(title: str, connector_id: str, tools: Sequence[mcp.types.Tool]) -> KeptListing:
    """Keep ``tools`` as the listing of the managed entry ``title``, replacing the one kept."""
    listed_at = datetime.now(UTC)
    body = [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools]
    async with _pool() as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO managed_entry_listings (title, connector_id, tools, listed_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (title) DO UPDATE SET connector_id = EXCLUDED.connector_id, tools = EXCLUDED.tools, "
            "listed_at = EXCLUDED.listed_at",
            (title, connector_id, Jsonb(body), listed_at),
        )
    return KeptListing(title=title, connector_id=connector_id, tools=list(tools), listed_at=listed_at)


async def forget_kept_listings(titles: Sequence[str]) -> int:
    """Delete the kept listings of the managed entries ``titles``; returns how many were deleted."""
    if not titles:
        return 0
    async with _pool() as pool, pool.connection() as conn, conn.cursor() as cur:
        await cur.execute("DELETE FROM managed_entry_listings WHERE title = ANY(%s)", (list(titles),))
        return cur.rowcount
