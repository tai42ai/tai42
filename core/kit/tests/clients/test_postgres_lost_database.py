"""A checkout that runs out of time: a busy pool is kept, a pool whose database is gone is replaced.

Hermetic: the client builds the kit's real pool over a fake driver connection, whose database the test takes away.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import psycopg
import pytest
from psycopg_pool import PoolTimeout
from tai42_contract.errors import ClientDisconnectedError

from tai42_kit.clients.impl import postgres as pg_mod
from tai42_kit.loop_bound import release_loop_bound_resources

_KWARGS = {"dsn": "postgresql://u@h/db", "min_size": 1, "max_size": 1}


class _Database:
    def __init__(self) -> None:
        self.up = True

    def answer(self) -> None:
        if not self.up:
            raise psycopg.OperationalError("connection refused")


class _FakePgconn:
    transaction_status = psycopg.pq.TransactionStatus.IDLE


class _FakeConn:
    def __init__(self, database: _Database) -> None:
        self._database = database
        self.pgconn = _FakePgconn()
        self.adapters = psycopg.adapters
        self.closed = False
        self.autocommit = False

    async def execute(self, *args: Any, **kwargs: Any) -> None:
        try:
            self._database.answer()
        except psycopg.OperationalError:
            self.pgconn.transaction_status = psycopg.pq.TransactionStatus.UNKNOWN
            raise

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit = value

    async def rollback(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> _FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
async def database(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Database]:
    database = _Database()

    async def _connect(conninfo: str, **kwargs: Any) -> _FakeConn:
        database.answer()
        return _FakeConn(database)

    async def _configure(conn: Any) -> None:
        pass

    monkeypatch.setattr(pg_mod.AsyncConnection, "connect", _connect)
    monkeypatch.setattr(pg_mod, "configure_platform_json", _configure)
    try:
        yield database
    finally:
        await release_loop_bound_resources()


async def test_a_pool_whose_database_is_gone_is_replaced_once_it_is_back(database: _Database) -> None:
    client = pg_mod.PostgresClient()
    async with client.current(**_KWARGS) as pool, pool.connection():
        pass
    database.up = False

    with pytest.raises(ClientDisconnectedError, match="no working connection to the database"):
        async with client.current(**_KWARGS) as severed, severed.connection(timeout=0.2):
            pass

    with pytest.raises(psycopg.OperationalError, match="connection refused"):
        async with client.current(**_KWARGS):
            pass

    database.up = True
    async with client.current(**_KWARGS) as fresh, fresh.connection():
        assert fresh is not pool


async def test_a_busy_pool_is_kept_when_a_checkout_runs_out_of_time(database: _Database) -> None:
    client = pg_mod.PostgresClient()
    async with client.current(**_KWARGS) as pool, pool.connection():
        with pytest.raises(PoolTimeout):
            async with client.current(**_KWARGS) as busy, busy.connection(timeout=0.2):
                pass
    async with client.current(**_KWARGS) as again, again.connection():
        assert again is pool
