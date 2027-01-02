"""One SQL statement run on a store component's database, outside the store under test."""

from __future__ import annotations

from psycopg.abc import QueryNoTemplate
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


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


async def a_statement_waits_on_a_lock(*, component: str = SKELETON_COMPONENT) -> bool:
    """Whether a statement on ``component``'s database waits on a lock another transaction holds."""
    waiting = await fetch_store_value(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()",
        component=component,
    )
    return bool(waiting)


async def lock_waiters(*, component: str = SKELETON_COMPONENT) -> int:
    """How many of ``component``'s database sessions wait for a lock of any kind now."""
    waiting = await fetch_store_value("SELECT count(*) FROM pg_locks WHERE NOT granted", component=component)
    assert isinstance(waiting, int)
    return waiting


async def advisory_lock_waiters(*, component: str = SKELETON_COMPONENT) -> int:
    """How many of ``component``'s database sessions wait for an advisory lock now."""
    waiting = await fetch_store_value(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted", component=component
    )
    assert isinstance(waiting, int)
    return waiting
