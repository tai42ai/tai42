"""One run of the real connector token store: the store, the connector id scoping its rows, the ids it made."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from tai42_contract.connectors.store import ConnectionSlot
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import apply_migrations
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings
from tests._store_sql import execute_store_sql

from tai42_skeleton.connectors.settings import connector_store_settings
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore
from tai42_skeleton.db import skeleton_entry

from .._real_pg_opt_in import require_real_pg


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

    def slot(self, owner: str = "user:alice", visibility: str = "private", *, single: bool = True) -> ConnectionSlot:
        """A slot of this run's connector (scoped by the per-run connector id)."""
        return ConnectionSlot(connector_id=self.token, owner=owner, visibility=visibility, single=single)  # type: ignore[arg-type]

    async def drop_connections(self) -> None:
        """Drop this run's durable connection rows (scoped by its connector) and every Redis cache key it touched
        (scoped by its connection ids), so a shared database and a shared Redis stay isolated."""
        await execute_store_sql("DELETE FROM connector_connections WHERE connector_id = %s", (self.token,))
        if self.cids:
            async with client_ctx(RedisClient, connector_store_settings().redis) as client:
                for cid in self.cids:
                    await client.delete(self.store._rec_key(cid))


@asynccontextmanager
async def real_token_store_run(token_prefix: str, *, needs: str) -> AsyncIterator[TokenStoreRun]:
    """A run of the real token store over the migrated live Postgres and Redis, its connections dropped after it.

    Opt-in: without ``TAI42_SKELETON_REAL_PG`` the test skips visibly, naming ``needs`` — what only a real
    backend proves."""
    require_real_pg(f"a live Redis at CONNECTOR_STORE_REDIS_URL too: {needs}")
    reset_all_settings()
    await apply_migrations([skeleton_entry()])
    run = TokenStoreRun(store=RedisPgConnectorTokenStore(), token=f"{token_prefix}-{uuid.uuid4().hex[:12]}")
    try:
        yield run
    finally:
        await run.drop_connections()
        await release_loop_bound_resources()
