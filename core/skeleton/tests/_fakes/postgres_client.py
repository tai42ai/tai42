"""A ``client_ctx`` stand-in that hands a store an in-memory fake as its Postgres pool."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from tai42_kit.clients.impl.postgres import PostgresClient


def fake_postgres_client_ctx[T](fake: T) -> Callable[..., AbstractAsyncContextManager[T]]:
    """A ``client_ctx`` that yields ``fake`` for a ``PostgresClient`` and refuses any other client class."""

    @asynccontextmanager
    async def client_ctx(client_cls: type, settings: Any = None, **kwargs: Any) -> AsyncIterator[T]:
        if client_cls is not PostgresClient:
            raise AssertionError(f"unexpected client_cls in fake: {client_cls!r}")
        yield fake

    return client_ctx
