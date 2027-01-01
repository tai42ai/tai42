"""Stand-ins for the pooled client seam a consumer's tests patch or bind.

``client_ctx_yielding`` and ``client_ctx_by_class`` replace a module's ``client_ctx``. The three
facets stand in for an app's ``clients`` facet: one answers each client class with the client a
test set for it, one answers every class with the one client a test set, and one is the real
pooled facade. ``queued_response`` is a reply a fake HTTP client answers with.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from typing import Any, override

import httpx
from tai42_contract.app import AppClients

from tai42_kit.clients.facade import client_ctx

__all__ = [
    "ClientsByClass",
    "ClientsYieldingOne",
    "PooledClients",
    "client_ctx_by_class",
    "client_ctx_yielding",
    "queued_response",
]


def client_ctx_yielding[T](client: T) -> Callable[..., AbstractAsyncContextManager[T]]:
    """A ``client_ctx`` that yields ``client`` for any client class, ignoring its settings, pool and fresh arguments."""

    @asynccontextmanager
    async def yielding(_client_cls: type, *_args: Any, **_kwargs: Any) -> AsyncIterator[T]:
        yield client

    return yielding


def client_ctx_by_class(
    clients: Mapping[type, Any], opened: list[type] | None = None
) -> Callable[..., AbstractAsyncContextManager[Any]]:
    """A ``client_ctx`` that yields ``clients[client_cls]`` and refuses a client class ``clients`` lacks.

    Each opened client class is appended to ``opened`` when it is given.
    """

    @asynccontextmanager
    async def by_class(client_cls: type, *_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        if opened is not None:
            opened.append(client_cls)
        if client_cls not in clients:
            raise AssertionError(f"unexpected client class: {client_cls!r}")
        yield clients[client_cls]

    return by_class


class ClientsByClass:
    """A ``clients`` facet answering each client class with ``by_class[client_cls]``.

    Every opening is recorded in ``openings`` as its class, settings and keyword arguments; a class
    no client was set for is refused.
    """

    def __init__(self) -> None:
        """Start with no client set for any class."""
        self.by_class: dict[type, Any] = {}
        self.openings: list[dict[str, Any]] = []

    def client_ctx(self, client_cls: type, settings: Any = None, **kwargs: Any) -> AbstractAsyncContextManager[Any]:
        """Record the opening and answer with the client set for ``client_cls``."""
        self.openings.append({"client_cls": client_cls, "settings": settings, **kwargs})
        if client_cls not in self.by_class:
            raise RuntimeError(f"test must set a stub client for {client_cls.__name__}")
        return nullcontext(self.by_class[client_cls])


class ClientsYieldingOne(AppClients):
    """A ``clients`` facet answering every client class with ``client``, refused while it is unset."""

    def __init__(self) -> None:
        """Start with no client set."""
        self.client: Any = None

    @override
    def client_ctx(self, client_cls: type, settings: Any = None, **kwargs: Any) -> AbstractAsyncContextManager[Any]:
        """Answer with the one client set."""
        if self.client is None:
            raise RuntimeError(f"test must set the stub client before opening {client_cls.__name__}")
        return nullcontext(self.client)


class PooledClients:
    """A ``clients`` facet that is the kit's real pooled ``client_ctx``."""

    def client_ctx(
        self, client_cls: Any, settings: Any = None, *, fresh: bool = False, **kwargs: Any
    ) -> AbstractAsyncContextManager[Any]:
        """Open ``client_cls`` through the kit's pooled facade."""
        return client_ctx(client_cls, settings, fresh=fresh, **kwargs)


def queued_response(
    status_code: int, *, json: Any = None, text: str | None = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    """A real ``httpx.Response``, with a request attached, for a fake HTTP client to answer with."""
    kwargs: dict[str, Any] = {"request": httpx.Request("POST", "https://queued.example/")}
    if json is not None:
        kwargs["json"] = json
    if text is not None:
        kwargs["text"] = text
    if headers is not None:
        kwargs["headers"] = headers
    return httpx.Response(status_code, **kwargs)
