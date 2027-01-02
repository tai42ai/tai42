"""A kept listing on real Postgres: a tool's input schema reads back in the order the server listed it, a listing
whose text is refused replaces nothing, a write on a caller's connection stands or falls with its transaction, and
listings read whole are written back as they were.

It needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and point ``TAI_DATABASE_DEFAULT_PG_*`` at a live
Postgres. Selected without them, it fails.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import mcp.types
import pytest
from psycopg import AsyncConnection, Rollback
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.connectors.store.listing_store import (
    KeptListing,
    forget_connector_listings,
    forget_kept_listings,
    keep_listing,
    read_all_listings,
    read_connector_listings,
    read_kept_listing,
    restore_listings,
)
from tai42_skeleton.db.discovery import SKELETON_COMPONENT

from .._env_gated_tiers import require_real_pg
from .._platform_chains import apply_platform_chains
from .._refused_text import each_refused_text
from .._written_order import FORM, written

pytestmark = pytest.mark.integration


@pytest.fixture
async def title() -> AsyncIterator[str]:
    require_real_pg("a json column's member order")
    reset_all_settings()
    await apply_platform_chains()
    title = f"entry_{uuid.uuid4().hex[:12]}"
    yield title
    await forget_kept_listings([title])


@pytest.fixture
async def connector(title: str) -> AsyncIterator[str]:
    """A connector of its own, its listings kept under titles that start with ``title``."""
    connector = f"{title}_connector"
    yield connector
    await forget_connector_listings(connector)


@pytest.fixture
async def conn(title: str) -> AsyncIterator[AsyncConnection[Any]]:
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
    ):
        yield conn


def _tool(name: str) -> mcp.types.Tool:
    return mcp.types.Tool(name=name, inputSchema=FORM)


async def test_a_kept_tools_input_schema_reads_back_as_listed(title: str) -> None:
    await keep_listing(title, "connector", [mcp.types.Tool(name="ask", inputSchema=FORM)])
    kept = await read_kept_listing(title)
    assert kept is not None
    assert [written(tool.inputSchema) for tool in kept.tools] == [written(FORM)]


@each_refused_text
async def test_a_listing_whose_text_is_refused_leaves_the_one_kept_before(
    title: str, text: str, refusal: type[Exception]
) -> None:
    await keep_listing(title, "connector", [mcp.types.Tool(name="ask", inputSchema=FORM)])
    before = await read_kept_listing(title)
    with pytest.raises(refusal):
        await keep_listing(title, "connector", [mcp.types.Tool(name="ask", description=text, inputSchema=FORM)])
    assert await read_kept_listing(title) == before


async def test_a_connectors_listings_are_read_and_forgotten_together(title: str, connector: str) -> None:
    other = await keep_listing(title, "another-connector", [_tool("ask")])
    second = await keep_listing(f"{title}_b", connector, [_tool("send")])
    first = await keep_listing(f"{title}_a", connector, [_tool("ask")])

    assert await read_connector_listings(connector) == [first, second]
    assert await forget_connector_listings(connector) == 2
    assert await read_connector_listings(connector) == []
    assert await read_kept_listing(title) == other


async def test_a_keep_on_a_callers_connection_commits_with_it(
    title: str, connector: str, conn: AsyncConnection[Any]
) -> None:
    async with conn.transaction():
        kept = await keep_listing(title, connector, [_tool("ask")], conn=conn)
        assert await read_connector_listings(connector, conn=conn) == [kept]
        assert kept in await read_all_listings(conn=conn)
        assert await read_connector_listings(connector) == []
    assert await read_connector_listings(connector) == [kept]


async def test_a_callers_rollback_undoes_every_write_on_its_connection(
    title: str, connector: str, conn: AsyncConnection[Any]
) -> None:
    before = await keep_listing(title, connector, [_tool("ask")])

    async with conn.transaction():
        await keep_listing(title, connector, [_tool("send")], conn=conn)
        raise Rollback
    assert await read_connector_listings(connector) == [before]

    async with conn.transaction():
        assert await forget_connector_listings(connector, conn=conn) == 1
        raise Rollback
    assert await read_connector_listings(connector) == [before]

    async with conn.transaction():
        added = replace(before, title=f"{title}_b")
        assert await restore_listings([added], overwrite=False, conn=conn) == ["created"]
        raise Rollback
    assert await read_connector_listings(connector) == [before]


async def test_listings_read_whole_are_written_back_as_they_were(title: str, connector: str) -> None:
    await keep_listing(f"{title}_a", connector, [_tool("ask"), _tool("send")])
    await keep_listing(f"{title}_b", connector, [])
    stored = [kept for kept in await read_all_listings() if kept.connector_id == connector]
    assert [kept.title for kept in stored] == [f"{title}_a", f"{title}_b"]
    await forget_connector_listings(connector)

    assert await restore_listings(stored, overwrite=False) == ["created", "created"]

    restored = await read_connector_listings(connector)
    assert restored == stored
    assert [written(tool.inputSchema) for tool in restored[0].tools] == [written(FORM), written(FORM)]


@pytest.mark.parametrize(("overwrite", "outcome"), [(False, "skipped_existing"), (True, "updated")])
async def test_a_restore_over_a_kept_listing_replaces_it_only_when_asked(
    title: str, connector: str, overwrite: bool, outcome: str
) -> None:
    current = await keep_listing(title, connector, [_tool("ask")])
    older = KeptListing(title, connector, [_tool("send")], current.listed_at - timedelta(days=1))
    absent = replace(older, title=f"{title}_b")

    assert await restore_listings([older, absent], overwrite=overwrite) == [outcome, "created"]
    assert await read_connector_listings(connector) == [older if overwrite else current, absent]


@each_refused_text
async def test_a_restore_with_a_refused_listing_writes_none(
    title: str, connector: str, text: str, refusal: type[Exception]
) -> None:
    current = await keep_listing(title, connector, [_tool("ask")])
    refused = replace(current, title=f"{title}_b", tools=[mcp.types.Tool(name="ask", description=text, inputSchema={})])
    replacing = replace(current, tools=[_tool("send")])

    with pytest.raises(refusal):
        await restore_listings([replacing, refused], overwrite=True)
    assert await read_connector_listings(connector) == [current]
