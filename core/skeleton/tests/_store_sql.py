"""One SQL statement run on a store component's database, outside the store under test."""

from __future__ import annotations

from psycopg.abc import QueryNoTemplate
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT


async def execute_store_sql(sql: QueryNoTemplate, params: tuple = (), *, component: str = SKELETON_COMPONENT) -> None:
    """Execute ``sql`` with ``params`` on its own connection to ``component``'s database."""
    async with (
        client_ctx(PostgresClient, component_store_settings(component)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)


async def fetch_store_value(sql: QueryNoTemplate, params: tuple = (), *, component: str = SKELETON_COMPONENT) -> object:
    """The first column of the first row ``sql`` with ``params`` reads from ``component``'s database, or ``None``."""
    async with (
        client_ctx(PostgresClient, component_store_settings(component)) as pool,
        pool.connection() as conn,
        conn.cursor() as cur,
    ):
        await cur.execute(sql, params)
        row = await cur.fetchone()
    return None if row is None else row[0]
