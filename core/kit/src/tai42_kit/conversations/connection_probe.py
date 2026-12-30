"""The periodic probe a channel plugin runs over its connector's connections: does each credential still stand?

:func:`start_connection_probe` starts one loop per serving generation. Each interval one process of the
deployment, the one that takes the connector's lease, asks the vendor about every ``connected`` connection
through the plugin's own read. A credential the vendor refused is written on its connection; any other
failure is logged and leaves the connection as it is.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING

from tai42_contract.app import tai42_app
from tai42_contract.connectors.models import ConnectionRefusal, ResolvedConnection

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

type OpenRedis = Callable[[], AbstractAsyncContextManager[Redis]]
type CredentialRead = Callable[[ResolvedConnection], Awaitable[str | None]]


def start_connection_probe(connector_id: str, open_redis: OpenRedis, read: CredentialRead) -> None:
    """Start the probe of ``connector_id``'s connections; called from the plugin's ``on_post_swap`` handler.

    ``open_redis`` opens the plugin's own store, where the lease is kept. ``read`` makes the vendor call with
    the connection's credential: it returns ``None`` where the credential stands and the vendor's text where
    the vendor refused it, and raises on any other failure. The loop ends with the generation that serves now.
    """
    task = asyncio.create_task(_probe_loop(connector_id, open_redis, read), name=f"tai-channel-probe-{connector_id}")
    task.add_done_callback(_on_probe_done)

    async def _cancel() -> None:
        task.cancel()
        await asyncio.wait((task,))

    tai42_app.lifecycle.register_periodic_loop(_cancel)


async def _probe_loop(connector_id: str, open_redis: OpenRedis, read: CredentialRead) -> None:
    """Run a tick every interval for the life of the generation; a failing tick is logged and the loop goes on."""
    while True:
        interval = tai42_app.channels.probe_interval_seconds()
        await asyncio.sleep(interval)
        try:
            await _probe_tick(connector_id, open_redis, read, lease_seconds=interval)
        except Exception:
            logger.error("channel probe %s: tick failed; the next one follows", connector_id, exc_info=True)


async def _probe_tick(connector_id: str, open_redis: OpenRedis, read: CredentialRead, *, lease_seconds: int) -> None:
    """Probe every ``connected`` connection, unless another process holds this interval's lease.

    The lease is left to expire: it marks the interval as probed, not the work as running.
    """
    async with open_redis() as redis:
        leased = await redis.set(f"channel:{connector_id}:probe", "1", nx=True, ex=lease_seconds)
    if not leased:
        return
    for facts in await tai42_app.connectors.list_connections(connector_id):
        if facts.state != "connected":
            continue
        try:
            await _probe_connection(facts.connection_id, read)
        except Exception:
            logger.error(
                "channel probe %s: connection %s could not be read; its record is unchanged",
                connector_id,
                facts.connection_id,
                exc_info=True,
            )


async def _probe_connection(connection_id: str, read: CredentialRead) -> None:
    connection = await tai42_app.connectors.resolve_by_id(connection_id)
    if connection is None:
        logger.info("channel probe: connection %s was removed before its read", connection_id)
        return
    if isinstance(connection, ConnectionRefusal):
        logger.warning("channel probe: connection %s is not served: %s", connection_id, connection.text)
        return
    refusal = await read(connection)
    if refusal is not None:
        await tai42_app.connectors.write_error(connection_id, refusal)


def _on_probe_done(task: asyncio.Task[None]) -> None:
    """Surface an unexpected death of the loop at ERROR; a cancellation is silent."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("%s died unexpectedly", task.get_name(), exc_info=exc)


__all__ = ["CredentialRead", "OpenRedis", "start_connection_probe"]
