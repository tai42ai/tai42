"""The app pool of the skeleton's database, which its stores lease from for all work without a dedicated pool."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


def skeleton_pool() -> AbstractAsyncContextManager[AsyncConnectionPool[AsyncConnection[TupleRow]]]:
    """The skeleton database's pool, one per event loop for every store, closed with the process's other clients."""
    return client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT))


__all__ = ["skeleton_pool"]
