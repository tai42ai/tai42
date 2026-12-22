"""The skeleton database's dedicated pools, one per role, loop and client epoch, apart from the skeleton pool.

A connection held through a body that leases the skeleton pool runs on a pool of its role; on a
pool of its own a held connection never waits for a connection the bodies hold.
"""

from __future__ import annotations

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool
from tai42_kit.clients.impl.postgres import open_dedicated_pool
from tai42_kit.db import component_store_settings
from tai42_kit.loop_bound import LoopRegistryMap, ResourceRegistry
from tai42_kit.loop_bound.registry import CleanupFn

from tai42_skeleton.db.discovery import SKELETON_COMPONENT


class DedicatedPoolRegistry(ResourceRegistry):
    """Per-loop, per-epoch cache of the skeleton database's dedicated pools, one per role."""

    async def pool(self, role: str) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
        """The skeleton database's pool of ``role``, opened on the first lease of the role, loop and client epoch.

        Sized by the skeleton database's own pool settings and named with the ``role`` suffix.
        """

        async def _open() -> tuple[AsyncConnectionPool[AsyncConnection[TupleRow]], CleanupFn]:
            pool = await open_dedicated_pool(component_store_settings(SKELETON_COMPONENT), role=role)
            return pool, pool.close

        return await self._get_or_init_resource(role, _open)


_registries: LoopRegistryMap[DedicatedPoolRegistry] = LoopRegistryMap(DedicatedPoolRegistry)


async def dedicated_pool(role: str) -> AsyncConnectionPool[AsyncConnection[TupleRow]]:
    """The running loop's skeleton-database pool of ``role``, released with the loop's kit resources."""
    return await _registries.current().pool(role)


__all__ = ["DedicatedPoolRegistry", "dedicated_pool"]
