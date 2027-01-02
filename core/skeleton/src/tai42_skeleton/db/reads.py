"""The connection a read of the skeleton's database runs on."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from tai42_kit.clients.impl.postgres import read_connection

from tai42_skeleton.db.pool import skeleton_pool


@asynccontextmanager
async def skeleton_reading(conn: AsyncConnection[Any] | None) -> AsyncIterator[AsyncConnection[Any]]:
    """``conn``, whose transaction the read then runs in, or without one a connection of the skeleton's own pool."""
    if conn is not None:
        yield conn
        return
    async with skeleton_pool() as pool, read_connection(pool) as own:
        yield own


__all__ = ["skeleton_reading"]
