"""The generic client facade — one way to get any pooled client.

``client_ctx(SomeClient, settings)`` returns an async context manager yielding a
connected client, pooled and reused per event-loop + connection params (the
pooling lives in ``PooledClient``). A client is a plain ``PooledClient`` subclass,
and callers reach it by class — no container, no wiring.

- ``settings`` (a ``ClientSettings``) supplies connection kwargs via
  ``client_kwargs()``; or pass raw ``**kwargs`` for clients with none.
- ``fresh=True`` yields a one-shot client built outside the pool and closed on
  exit (for a blocking op that must not hold a shared-pool connection).
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from tai42_kit.clients.base import PooledClient
from tai42_kit.clients.settings import ClientSettings
from tai42_kit.utils.uncancellable_wait import wait_through_cancellation


def client_ctx[T](
    client_cls: type[PooledClient[T]],
    settings: ClientSettings | None = None,
    *,
    fresh: bool = False,
    **kwargs: Any,
) -> AbstractAsyncContextManager[T]:
    """Return an async context manager yielding a connected client for ``client_cls``.

    Pass either ``settings`` (its ``client_kwargs()`` supplies the connection kwargs) or raw
    ``**kwargs``, never both. ``fresh=True`` builds a one-shot client outside the pool and closes it
    on exit; otherwise the client is pooled and reused per event-loop + connection params.
    """
    if settings is not None and kwargs:
        raise ValueError("client_ctx: pass either `settings` or **kwargs, not both")
    kw = settings.client_kwargs() if settings is not None else kwargs
    if fresh:
        return _fresh_client(client_cls, kw)
    return client_cls().current(**kw)


@asynccontextmanager
async def _fresh_client[T](client_cls: type[PooledClient[T]], kw: dict) -> AsyncIterator[T]:
    """Yield a one-shot client; its close runs to its end through every cancellation of the caller.

    A cancellation met during the close is raised once the close has ended, a close failure noted on it.
    """
    inst = client_cls()
    client = await inst._create(**kw)
    try:
        yield client
    finally:
        closing = asyncio.ensure_future(inst._close(client))
        cancelled = await wait_through_cancellation(closing)
        if cancelled is not None:
            if not closing.cancelled() and (failure := closing.exception()) is not None:
                cancelled.add_note(f"closing the fresh {client_cls.__name__} failed: {failure!r}")
            raise cancelled
        closing.result()
