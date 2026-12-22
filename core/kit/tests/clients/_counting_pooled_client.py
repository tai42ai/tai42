"""A pooled client over in-memory connections that counts, on its class, each one it creates and closes."""

from __future__ import annotations

from typing import Any, ClassVar

from tai42_kit.clients import PooledClient


class FakeConnection:
    """An in-memory connection: the options it was created with, and whether it was closed."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = False


class CountingPooledClient(PooledClient[FakeConnection]):
    """Counts on its class each connection it creates and closes; with ``close_raises`` a close fails once counted.

    The pool is keyed by class, so a test takes a subclass of its own (:func:`counting_client_class`).
    """

    created: ClassVar[int] = 0
    closed: ClassVar[int] = 0
    close_raises: ClassVar[bool] = False

    async def _create(self, **kwargs: Any) -> FakeConnection:
        type(self).created += 1
        return FakeConnection(**kwargs)

    async def _close(self, client: FakeConnection) -> None:
        type(self).closed += 1
        client.closed = True
        if self.close_raises:
            raise RuntimeError("close boom")


def counting_client_class(*, close_raises: bool = False) -> type[CountingPooledClient]:
    """A fresh :class:`CountingPooledClient` subclass, so its pool and its counts start empty."""

    class _CountingClient(CountingPooledClient):
        pass

    _CountingClient.close_raises = close_raises
    return _CountingClient
