"""One in-memory database behind the skeleton's pool, made of the fakes of its tables.

A part is a fake pool of some tables: its ``connection()`` answers a connection with ``transaction()``,
``cursor()`` and ``set_autocommit()``. Each statement runs on the part that serves it, all of them on one
connection and in one transaction of the whole database: a block that raises is undone in every part it
touched, and a statement that raised inside one fails every later statement of it, as Postgres does.
Under a given live Postgres every table no part serves is the live one.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

import pytest
from psycopg.errors import InFailedSqlTransaction
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.postgres_testing import Query, statement_text
from tai42_kit.clients.testing import client_ctx_by_class
from tai42_kit.db import component_store_settings

import tai42_skeleton.db.pool as pool_module
from tai42_skeleton.db.discovery import SKELETON_COMPONENT

from .._env_gated_tiers import real_pg_given

_NAMED_TABLE: Final = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE|LOCK TABLE) (\w+)")


@dataclass(frozen=True, eq=False)
class _Part:
    """A fake pool, the tables it serves, and the starts of the statements it serves whatever table they name."""

    pool: Any
    tables: frozenset[str]
    claims: tuple[str, ...]


@dataclass(frozen=True)
class _Transaction:
    """One open block: the parts whose own transaction it has entered, each left with it."""

    entered: AsyncExitStack
    parts: set[_Part] = field(default_factory=set)


class _Cursor:
    def __init__(self, conn: _Connection, options: dict[str, Any], opened: AsyncExitStack) -> None:
        self._conn = conn
        self._options = options
        self._opened = opened
        self._cursors: dict[_Part, Any] = {}
        self._answering: Any = None

    async def execute(self, query: Query, *params: Any) -> _Cursor:
        """Run ``query`` on the part that serves it, whose answer the cursor then holds."""
        if self._conn.aborted:
            raise InFailedSqlTransaction("current transaction is aborted, commands ignored until end of transaction")
        try:
            part = self._conn.pg.part_of(query)
            on = await self._conn.on(part)
            if part not in self._cursors:
                self._cursors[part] = await self._opened.enter_async_context(on.cursor(**self._options))
            self._answering = self._cursors[part]
            await self._answering.execute(query, *params)
        except Exception:
            self._conn.aborted = self._conn.in_transaction
            raise
        return self

    @property
    def rowcount(self) -> int:
        return self._answering.rowcount

    async def fetchone(self) -> Any:
        return await self._answering.fetchone()

    async def fetchall(self) -> list[Any]:
        return await self._answering.fetchall()


class _Connection:
    """A connection to every part, each opened, and its transaction entered, at the first statement it serves."""

    def __init__(self, pg: FakeSkeletonPg, opened: AsyncExitStack) -> None:
        self.pg = pg
        self.autocommit = False
        self.aborted = False
        self._opened = opened
        self._connections: dict[_Part, Any] = {}
        self._transactions: list[_Transaction] = []

    @property
    def in_transaction(self) -> bool:
        return bool(self._transactions)

    async def on(self, part: _Part) -> Any:
        """``part``'s connection, inside every block now open."""
        if part not in self._connections:
            self._connections[part] = await self._opened.enter_async_context(part.pool.connection())
            if self.autocommit:
                await self._connections[part].set_autocommit(True)
        conn = self._connections[part]
        for block in self._transactions:
            if part not in block.parts:
                await block.entered.enter_async_context(conn.transaction())
                block.parts.add(part)
        return conn

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value
        for conn in self._connections.values():
            await conn.set_autocommit(value)

    @asynccontextmanager
    async def cursor(self, **options: Any) -> AsyncIterator[_Cursor]:
        async with AsyncExitStack() as opened:
            yield _Cursor(self, options, opened)

    async def execute(self, query: Query, *params: Any) -> _Cursor:
        """Run ``query`` on a cursor of its own, open until the connection closes."""
        cursor = await self._opened.enter_async_context(self.cursor())
        return await cursor.execute(query, *params)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        async with AsyncExitStack() as entered:
            self._transactions.append(_Transaction(entered))
            try:
                yield
            finally:
                self._transactions.pop()
                self.aborted = False


class FakeSkeletonPg:
    """The pool of the one database ``parts`` make, the later of two that serve one statement answering it, and
    ``rest`` the statements none of them serves."""

    def __init__(self, parts: tuple[_Part, ...] = (), *, rest: _Part | None = None) -> None:
        self._parts = parts
        self._rest = rest

    def serving(self, pool: Any, *tables: str, claims: tuple[str, ...] = ()) -> FakeSkeletonPg:
        """This database with ``pool`` serving ``tables`` and every statement that starts with one of ``claims``."""
        return FakeSkeletonPg((_Part(pool, frozenset(tables), claims), *self._parts), rest=self._rest)

    def part_of(self, query: Query) -> _Part:
        """The part that claims ``query``, else the one that serves the first table it names that any serves, else the
        rest."""
        norm = " ".join(statement_text(query).split())
        for part in self._parts:
            if norm.startswith(part.claims):
                return part
        for table in _NAMED_TABLE.findall(norm):
            for part in self._parts:
                if table in part.tables:
                    return part
        if self._rest is not None:
            return self._rest
        raise AssertionError(f"no part of the fake database serves: {norm!r}")

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[_Connection]:
        async with AsyncExitStack() as opened:
            yield _Connection(self, opened)


class _LivePool:
    """The live skeleton database's pool, opened through ``client_ctx`` on the loop that runs the statement."""

    def __init__(self, client_ctx: Callable[..., AbstractAsyncContextManager[Any]]) -> None:
        self._client_ctx = client_ctx

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        settings = component_store_settings(SKELETON_COMPONENT)
        async with self._client_ctx(PostgresClient, settings) as pool, pool.connection() as conn:
            yield conn


class _ServedClientCtx:
    """A ``client_ctx`` that yields ``pg`` for the Postgres client and refuses every other."""

    def __init__(self, pg: FakeSkeletonPg) -> None:
        self.pg = pg
        self._client_ctx = client_ctx_by_class({PostgresClient: pg})

    def __call__(self, *args: Any, **kwargs: Any) -> AbstractAsyncContextManager[Any]:
        return self._client_ctx(*args, **kwargs)


def _database_behind(client_ctx: Callable[..., AbstractAsyncContextManager[Any]]) -> FakeSkeletonPg:
    """The fake database ``client_ctx`` serves, else a new one: the live tables where they are given, no table
    where not."""
    if isinstance(client_ctx, _ServedClientCtx):
        return client_ctx.pg
    if real_pg_given():
        return FakeSkeletonPg(rest=_Part(_LivePool(client_ctx), frozenset(), ()))
    return FakeSkeletonPg()


def serve_skeleton_pg(monkeypatch: pytest.MonkeyPatch, pool: Any, *tables: str, claims: tuple[str, ...] = ()) -> None:
    """Add ``pool``, serving ``tables`` and the statements that start with one of ``claims``, to the database behind
    the skeleton's pool."""
    pg = _database_behind(pool_module.client_ctx)
    monkeypatch.setattr(pool_module, "client_ctx", _ServedClientCtx(pg.serving(pool, *tables, claims=claims)))
