"""A stateful in-memory model of the ``connector_connections`` table the connection store's Postgres half runs
against (its rows, its three partial unique indexes, transaction and savepoint rollback), the store's two backends
wired behind it, a stored connection to write, and a cache entry older than its row."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from fakeredis import aioredis
from psycopg import Rollback
from psycopg.errors import UniqueViolation
from tai42_contract.connectors.models import ConnectionFacts, ConnectionRecord
from tai42_contract.connectors.store import StoredConnection
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.postgres_testing import Query, statement_text
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.clients.testing import client_ctx_by_class

import tai42_skeleton.connectors.store.connection_cache as connection_cache
import tai42_skeleton.connectors.store.redis_pg as redis_pg
from tai42_skeleton.connectors.store.persistence import sealed_connection
from tai42_skeleton.connectors.store.redis_pg import _COLUMNS, RedisPgConnectorTokenStore, _connection, _values
from tai42_skeleton.utils.redis_typing import awaited

from .conftest import CID

_WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def stored(
    connection_id: str = CID,
    blob: bytes = b"sealed",
    session_expires_at: datetime | None = None,
    *,
    connector_id: str = "acme",
    owner: str = "user:alice",
    visibility: Literal["private", "shared"] = "private",
    single: bool | None = True,
    **facts: Any,
) -> StoredConnection:
    """A connection as the store holds it, its blob taken as given."""
    return StoredConnection(
        facts=ConnectionFacts(
            connection_id=connection_id,
            connector_id=connector_id,
            connector_display_name=connector_id.capitalize(),
            way="signin",
            kind="oauth",
            owner=owner,
            visibility=visibility,
            shared_with="*" if visibility == "shared" else None,
            single=single,
            created_at=_WHEN,
            credential_written_at=_WHEN,
            **facts,
        ),
        blob=blob,
        session_expires_at=session_expires_at,
    )


def _violation(index: str) -> UniqueViolation:
    """A UniqueViolation naming ``index``, as psycopg raises it."""

    class _Violation(UniqueViolation):
        diag: Any = SimpleNamespace(constraint_name=index)

    return _Violation()


def _lapsed(row: dict[str, Any]) -> bool:
    end = row["session_expires_at"]
    return end is not None and end <= datetime.now(UTC)


class FakePg:
    """The table: each row its column values by name, and its ``cache_version``."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.executed: list[tuple[str, Sequence[Any]]] = []
        self.transactions = 0

    def keep(self, *connections: StoredConnection, version: int = 1) -> None:
        """Put each connection in the table at ``version``, past the store."""
        for connection in connections:
            self.rows[connection.facts.connection_id] = {
                **dict(zip(_COLUMNS, _values(connection), strict=True)),
                "cache_version": version,
            }

    def held(self, connection_id: str) -> StoredConnection:
        """The connection as the table holds it."""
        return _connection(self.row(self.rows[connection_id]))

    def version(self, connection_id: str) -> int:
        return self.rows[connection_id]["cache_version"]

    def row(self, values: dict[str, Any]) -> tuple:
        # psycopg answers a jsonb column parsed.
        return tuple(getattr(values[name], "obj", values[name]) for name in _COLUMNS)

    def check_indexes(self, new: dict[str, Any]) -> None:
        """Raise the violation of the index another row holds against ``new``."""
        for cid, row in self.rows.items():
            if cid == new["connection_id"] or row["connector_id"] != new["connector_id"]:
                continue
            if new["single"] and row["single"] and new["visibility"] == row["visibility"]:
                if new["visibility"] == "shared":
                    raise _violation("connector_connections_shared_slot")
                if new["owner"] == row["owner"]:
                    raise _violation("connector_connections_private_slot")
            indexed = all(
                one["single"] is None and one["state"] != "revoked" and one["account_identity"] is not None
                for one in (new, row)
            )
            if indexed and new["account_identity"] == row["account_identity"]:
                raise _violation("connector_connections_account")

    def connection(self) -> FakeConn:
        return FakeConn(self)


class FakeCursor:
    def __init__(self, pg: FakePg) -> None:
        self._pg = pg
        self._answer: list[tuple] = []

    async def __aenter__(self) -> FakeCursor:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def execute(self, query: Query, params: Sequence[Any] = ()) -> None:
        sql = statement_text(query)
        self._pg.executed.append((sql, params))
        verb = sql.split(maxsplit=1)[0]
        self._answer = {
            "SELECT": self._select,
            "INSERT": self._insert,
            "UPDATE": self._update,
            "DELETE": self._delete,
            "WITH": self._end,
        }[verb](sql, params)

    async def fetchone(self) -> tuple | None:
        return self._answer[0] if self._answer else None

    async def fetchall(self) -> list[tuple]:
        return self._answer

    def _matching(self, where: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        """The rows the filter ``where`` leaves, by the comparisons it names, in id order."""
        values = iter(params)
        tests: list[Callable[[dict[str, Any]], bool]] = []

        def equal(column: str, *, negated: bool = False) -> None:
            value = next(values)
            tests.append(lambda row: (row[column] == value) is not negated)

        for term in where.split(" ORDER BY ", maxsplit=1)[0].split(" RETURNING ", maxsplit=1)[0].split(" AND "):
            match term.strip():
                case "(session_expires_at IS NULL OR session_expires_at > now())":
                    tests.append(lambda row: not _lapsed(row))
                case "session_expires_at <= now()":
                    tests.append(_lapsed)
                case "single":
                    tests.append(lambda row: row["single"] is True)
                case "single IS NULL":
                    tests.append(lambda row: row["single"] is None)
                case "state <> 'revoked'":
                    tests.append(lambda row: row["state"] != "revoked")
                case "visibility = 'private'":
                    tests.append(lambda row: row["visibility"] == "private")
                case "visibility = 'shared'":
                    tests.append(lambda row: row["visibility"] == "shared")
                case "(visibility = 'shared' OR owner = %s)":
                    owner = next(values)
                    tests.append(lambda row, owner=owner: row["visibility"] == "shared" or row["owner"] == owner)
                case "connection_id = ANY(%s::uuid[])":
                    ids = next(values)
                    tests.append(lambda row, ids=ids: row["connection_id"] in ids)
                case "connection_id <> %s":
                    equal("connection_id", negated=True)
                case other:
                    column, _, value = other.partition(" = ")
                    assert value == "%s", f"unmodelled filter {other!r}"
                    equal(column)
        return [row for _, row in sorted(self._pg.rows.items()) if all(test(row) for test in tests)]

    def _select(self, sql: str, params: Sequence[Any]) -> list[tuple]:
        if "pg_advisory_xact_lock" in sql:
            return [(1,)]
        _, _, where = sql.partition(" WHERE ")
        rows = self._matching(where, params) if where else [row for _, row in sorted(self._pg.rows.items())]
        if sql.startswith("SELECT connection_id, session_expires_at <= now()"):
            return [(row["connection_id"], _lapsed(row)) for row in rows]
        if sql.startswith("SELECT connection_id FROM"):
            return [(row["connection_id"],) for row in rows]
        return [(*self._pg.row(row), row["cache_version"]) for row in rows]

    def _insert(self, sql: str, params: Sequence[Any]) -> list[tuple]:
        new = dict(zip(_COLUMNS, params, strict=True))
        current = self._pg.rows.get(new["connection_id"])
        if current is not None and "DO NOTHING" in sql:
            return []
        return self._write(new, current)

    def _update(self, sql: str, params: Sequence[Any]) -> list[tuple]:
        *values, connection_id, expected_blob = params
        current = self._pg.rows.get(connection_id)
        if current is None or current["encrypted_blob"] != expected_blob:
            return []
        if sql.startswith("UPDATE connector_connections SET encrypted_blob = %s"):
            self._write({**current, "encrypted_blob": values[0]}, current)
            written = self._pg.rows[connection_id]
            return [(written["session_expires_at"], written["cache_version"])]
        return self._write(dict(zip(_COLUMNS, (connection_id, *values), strict=True)), current)

    def _write(self, new: dict[str, Any], current: dict[str, Any] | None) -> list[tuple]:
        self._pg.check_indexes(new)
        now = int(time.time() * 1_000_000)
        version = now if current is None else max(current["cache_version"] + 1, now)
        self._pg.rows[new["connection_id"]] = {**new, "cache_version": version}
        return [(version,)]

    def _delete(self, sql: str, params: Sequence[Any]) -> list[tuple]:
        gone = self._matching(sql.partition(" WHERE ")[2], params)
        for row in gone:
            del self._pg.rows[row["connection_id"]]
        if "RETURNING cache_version" in sql:
            return [(row["cache_version"],) for row in gone]
        if "RETURNING connection_id, cache_version" in sql:
            return [(row["connection_id"], row["cache_version"]) for row in gone]
        return [(*self._pg.row(row), row["cache_version"]) for row in gone]

    def _end(self, sql: str, params: Sequence[Any]) -> list[tuple]:
        connector_id, state_text, session_expires_at = params
        answer = []
        for row in self._matching("connector_id = %s AND state <> 'revoked'", (connector_id,)):
            ended = {
                **row,
                "state": "revoked",
                "state_text": state_text,
                "vendor_revocation": None,
                "single": None if row["single"] is None else False,
                "access_token_expires_at": None,
                "encrypted_blob": b"",
                "session_expires_at": session_expires_at,
            }
            ((version,),) = self._write(ended, row)
            answer.append((*self._pg.row(row), version))
        return answer


class FakeConn:
    def __init__(self, pg: FakePg) -> None:
        self._pg = pg

    async def __aenter__(self) -> FakeConn:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def set_autocommit(self, value: bool) -> None:
        """The reads' mode: nothing to model."""

    def cursor(self) -> FakeCursor:
        return FakeCursor(self._pg)

    async def execute(self, query: Query, params: Sequence[Any] = ()) -> None:
        await FakeCursor(self._pg).execute(query, params)

    def transaction(self) -> _Transaction:
        return _Transaction(self._pg)


class _Transaction:
    """A transaction or a savepoint: an exception puts the rows back, and goes on unless it is the ``Rollback``."""

    def __init__(self, pg: FakePg) -> None:
        self._pg = pg

    async def __aenter__(self) -> _Transaction:
        self._before = {cid: dict(row) for cid, row in self._pg.rows.items()}
        self._pg.transactions += 1
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, *exc: object) -> bool:
        self._pg.transactions -= 1
        if exc_type is None:
            return False
        self._pg.rows.clear()
        self._pg.rows.update(self._before)
        return issubclass(exc_type, Rollback)


class FlakyRedis:
    """A Lua-executing Redis whose named commands fail while ``down`` names them."""

    def __init__(self) -> None:
        self.real = aioredis.FakeRedis()
        self.down: set[str] = set()

    def __getattr__(self, name: str) -> Any:
        if name in self.down:
            raise ConnectionError(f"redis {name} is down")
        return getattr(self.real, name)

    async def entry(self, connection_id: str) -> dict[bytes, bytes]:
        """The cache entry as it lies in Redis."""
        return await awaited(self.real.hgetall(f"connectors:rec:{connection_id}"))


def wire_store(monkeypatch: pytest.MonkeyPatch, clients: list[type] | None = None) -> tuple[FlakyRedis, FakePg]:
    """The store's two backends in memory; ``clients`` records the client class each access asked for."""
    redis, pg = FlakyRedis(), FakePg()
    client_ctx = client_ctx_by_class({RedisClient: redis, PostgresClient: pg}, [] if clients is None else clients)
    monkeypatch.setattr(redis_pg, "client_ctx", client_ctx)
    monkeypatch.setattr(connection_cache, "client_ctx", client_ctx)
    return redis, pg


async def hold_older_entry(
    pg: FakePg, store: RedisPgConnectorTokenStore, older: ConnectionRecord, row: ConnectionRecord
) -> None:
    """Leave the cache serving ``older`` over the table's ``row``, as a write whose cache move failed does."""
    connection_id = row.connection_id
    version = pg.version(connection_id) if connection_id in pg.rows else 0
    pg.keep(sealed_connection(older), version=version + 1)
    await store.get(connection_id, durable=True)
    pg.keep(sealed_connection(row), version=version + 2)
