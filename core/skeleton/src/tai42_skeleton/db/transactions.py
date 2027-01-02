"""One transaction on a connection of the skeleton database's app pool."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_skeleton.db.pool import skeleton_pool


@asynccontextmanager
async def skeleton_transaction() -> AsyncIterator[Any]:
    """A connection of the skeleton's pool inside one transaction, committed whole or not at all."""
    async with skeleton_pool() as pool, pool.connection() as conn, conn.transaction():
        yield conn


__all__ = ["skeleton_transaction"]
