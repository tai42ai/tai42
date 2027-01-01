"""A ``fakeredis`` async client that is the kit client over kit connections.

Production Redis handles are :class:`~tai42_kit.clients.impl.redis.KitAsyncRedis`, whose
``pubsub(on_reconnect=...)`` runs a hook after each re-subscribe, over kit async
connections, which connect under their retry and run that hook unretried.
:class:`KitFakeRedis` keeps ``fakeredis``'s in-process server and takes the kit client's
``pubsub``, and its connections are the kit async connection class over ``fakeredis``'s
connection, so code that passes ``on_reconnect`` runs against the fake as it does against
the real client. That connection's writer reports whether it is closing, as the
``asyncio.StreamWriter`` a real connection writes through does, since a kit connection
reads it before each command.
"""

from __future__ import annotations

from typing import Any

from fakeredis import aioredis
from tai42_kit.clients.impl.redis import KitAsyncRedis
from tai42_kit.clients.impl.redis_connections import kit_async_connection_class


class _ClosingAwareFakeWriter(aioredis.FakeWriter):
    """``fakeredis``'s writer, closing once :meth:`close` has dropped its socket."""

    def is_closing(self) -> bool:
        """Whether the writer was closed, as ``asyncio.StreamWriter.is_closing`` reports it."""
        return self._socket is None


class _FakeStreamConnection(aioredis.FakeAsyncRedisConnection):
    """``fakeredis``'s async connection, writing through :class:`_ClosingAwareFakeWriter`."""

    async def _connect(self) -> None:
        await super()._connect()
        sock = self._sock
        assert sock is not None
        self._writer = _ClosingAwareFakeWriter(sock)


# The kit async connection class over ``fakeredis``'s async connection.
KitFakeConnection = kit_async_connection_class(_FakeStreamConnection)


class KitFakeRedis(aioredis.FakeRedis, KitAsyncRedis):
    """``fakeredis.aioredis.FakeRedis`` whose ``pubsub`` is the kit client's, over :data:`KitFakeConnection`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """``fakeredis``'s client from ``args`` / ``kwargs``, its connections :data:`KitFakeConnection`."""
        kwargs.setdefault("connection_class", KitFakeConnection)
        super().__init__(*args, **kwargs)

    @classmethod
    def from_url(
        cls,
        url: str,
        single_connection_client: bool = False,
        auto_close_connection_pool: bool | None = None,
        **kwargs: Any,
    ) -> KitFakeRedis:
        """``fakeredis``'s client for ``url``, its connections :data:`KitFakeConnection`."""
        kwargs.setdefault("connection_class", KitFakeConnection)
        client = super().from_url(
            url,
            single_connection_client=single_connection_client,
            auto_close_connection_pool=auto_close_connection_pool,
            **kwargs,
        )
        assert isinstance(client, cls)
        return client
