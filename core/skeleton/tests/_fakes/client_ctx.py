"""``client_ctx`` stand-ins a test patches over a module's pooled client seam, and their install."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

import fakeredis
import pytest
from fakeredis import aioredis
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.testing import client_ctx_by_class

from tai42_skeleton.app.bus import env_readers as bus_env_readers
from tai42_skeleton.app.bus import life as bus_life
from tai42_skeleton.app.bus import publish as bus_publish
from tai42_skeleton.app.bus import subscribe as bus_subscribe

from .._deployment_settings import turn_default_database_on
from .kit_redis import KitFakeRedis


def client_ctx_raising(
    error_type: type[BaseException], message: str
) -> Callable[..., AbstractAsyncContextManager[Any]]:
    """A ``client_ctx`` whose every opening raises a new ``error_type(message)``."""

    @asynccontextmanager
    async def client_ctx(client_cls: type, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        raise error_type(message)
        yield  # pragma: no cover - unreachable, makes the function an async generator

    return client_ctx


def client_ctx_recording(
    openings: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> Callable[..., AbstractAsyncContextManager[None]]:
    """A ``client_ctx`` that appends each opening's arguments to ``openings`` and yields ``None``."""

    @asynccontextmanager
    async def client_ctx(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        openings.append((args, kwargs))
        yield None

    return client_ctx


def client_ctx_on_server[R: aioredis.FakeRedis](
    server: fakeredis.FakeServer, client_type: type[R] = KitFakeRedis
) -> Callable[..., AbstractAsyncContextManager[R]]:
    """A ``client_ctx`` whose every opening is a new ``client_type`` handle on ``server``, closed on exit."""

    @asynccontextmanager
    async def client_ctx(client_cls: type, *args: Any, **kwargs: Any) -> AsyncIterator[R]:
        client = client_type(server=server, decode_responses=True)
        try:
            yield client
        finally:
            await client.aclose()

    return client_ctx


def serve_fake_postgres(monkeypatch: pytest.MonkeyPatch, store_module: object, pool: Any) -> None:
    """Serve ``store_module``'s Postgres from ``pool`` through its ``client_ctx``, any other client class refused.
    The store resolves its bound database through the registry, so the default database is turned on."""
    turn_default_database_on(monkeypatch)
    monkeypatch.setattr(store_module, "client_ctx", client_ctx_by_class({PostgresClient: pool}))


def serve_bus(monkeypatch: pytest.MonkeyPatch, client_ctx: Callable[..., Any]) -> None:
    """Open every worker bus connection through ``client_ctx``."""
    for module in (bus_env_readers, bus_life, bus_publish, bus_subscribe):
        monkeypatch.setattr(module, "client_ctx", client_ctx)
