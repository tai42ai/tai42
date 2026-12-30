"""The connection a read of the skeleton's database runs on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient, read_connection
from tai42_kit.db import component_store_settings

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


@asynccontextmanager
async def skeleton_reading(conn: AsyncConnection[Any] | None) -> AsyncIterator[AsyncConnection[Any]]:
    """``conn``, whose transaction the read then runs in, or without one a connection of the skeleton's own pool."""
    if conn is not None:
        yield conn
        return
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        read_connection(pool) as own,
    ):
        yield own


__all__ = ["skeleton_reading"]
