"""The skeleton database's transaction the ownership acts' two tables are written in outside the principal guard."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT


@asynccontextmanager
async def act_transaction() -> AsyncIterator[Any]:
    """A connection of the skeleton's pool inside one transaction, committed whole or not at all."""
    async with (
        client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
        pool.connection() as conn,
        conn.transaction(),
    ):
        yield conn


__all__ = ["act_transaction"]
