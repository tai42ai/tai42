"""One run of the real connector token store: the store, the connector id scoping its rows, the ids it made."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from tai42_contract.connectors.store import ConnectionSlot, StoredConnection
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from .._env_gated_tiers import require_real_pg, require_real_redis
from .._platform_chains import apply_platform_chains
from ._connections_pg import stored


@dataclass
class TokenStoreRun:
    store: RedisPgConnectorTokenStore
    token: str
    cids: list[str] = field(default_factory=list)

    def cid(self) -> str:
        """A fresh connection id, kept so the run can drop its cache keys."""
        value = str(uuid.uuid4())
        self.cids.append(value)
        return value

    def connection(self, blob: bytes, *, connection_id: str | None = None, **facts: Any) -> StoredConnection:
        """A connection of this run's connector, under a fresh id where none is given; ``facts`` as ``stored`` takes."""
        return stored(connection_id or self.cid(), blob, connector_id=self.token, **facts)

    def slot(self, owner: str = "user:alice", *, shared: bool = False) -> ConnectionSlot:
        """A slot of this run's connector."""
        return ConnectionSlot(connector_id=self.token, owner=owner, visibility="shared" if shared else "private")

    async def drop_connections(self) -> None:
        """Drop this run's durable connection rows (scoped by its connector) and every Redis cache key it touched
        (scoped by its connection ids), so a shared database and a shared Redis stay isolated."""
        await execute_store_sql("DELETE FROM connector_connections WHERE connector_id = %s", (self.token,))
        if self.cids:
            async with client_ctx(RedisClient, connector_store_settings().redis) as client:
                for cid in self.cids:
                    await client.delete(self.store._cache.key(cid))


@asynccontextmanager
async def real_token_store_run(token_prefix: str, *, needs: str) -> AsyncIterator[TokenStoreRun]:
    """A run of the real token store over the migrated live Postgres and Redis, its connections dropped after it.

    Without ``TAI42_SKELETON_REAL_PG`` or ``CONNECTOR_STORE_REDIS_URL`` the test fails, naming the variable and
    ``needs``, what only a real backend proves."""
    require_real_pg(needs)
    require_real_redis(needs, env="CONNECTOR_STORE_REDIS_URL")
    reset_all_settings()
    await apply_platform_chains()
    run = TokenStoreRun(store=RedisPgConnectorTokenStore(), token=f"{token_prefix}_{uuid.uuid4().hex[:12]}")
    try:
        yield run
    finally:
        await run.drop_connections()
