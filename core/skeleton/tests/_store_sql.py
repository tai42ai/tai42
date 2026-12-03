"""One SQL statement run on a store component's database, outside the store under test."""

from __future__ import annotations

from typing import LiteralString

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT


async def execute_store_sql(sql: LiteralString, params: tuple = (), *, component: str = SKELETON_COMPONENT) -> None:
    """Execute ``sql`` with ``params`` on its own connection to ``component``'s database."""
    async with (
        client_ctx(PostgresClient, component_store_settings(component)) as pool,
        pool.connection() as conn,
    ):
        await conn.execute(sql, params)
