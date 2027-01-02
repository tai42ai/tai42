"""Connector token store: de-tenant + pooled-client conformance.

Covers the two architectural standards applied on copy-in:

* De-tenant — the store keys every record by ``connection_id`` alone: the Redis
  key is ``rec:{cid}`` (no tenant segment) and every SQL statement references
  ``connection_id`` and never ``client_name``; the contract ABC exposes ``list``
  (not ``list_for_tenant``) and tenant-free method signatures.
* Pooling — Redis and Postgres are reached only through the kit pooled clients
  (``RedisClient`` / ``PostgresClient`` via ``client_ctx``); the connector source
  tree opens no raw ``psycopg_pool`` / ``httpx`` / ``fastmcp`` client.

The round-trip runs the real store logic against in-memory fakes injected in
place of the pooled clients.
"""

from __future__ import annotations

import inspect
import pathlib
from collections.abc import Callable
from typing import Any

import pytest
from tai42_contract.connectors.store import ConnectorTokenStore
from tai42_kit.clients.impl.postgres import PostgresClient
from tai42_kit.clients.impl.redis import RedisClient

import tai42_skeleton.connectors.store.connection_cache as connection_cache
import tai42_skeleton.connectors.store.redis_pg as redis_pg
import tai42_skeleton.db.pool as pool_module
from tai42_skeleton.connectors.store.redis_pg import RedisPgConnectorTokenStore

from ._connections_pg import FakePg, FlakyRedis, stored, wire_store
from .conftest import CID

_CONNECTORS_DIR = pathlib.Path(redis_pg.__file__).resolve().parents[1]


@pytest.fixture
def client_classes() -> list[type]:
    """The pooled-client class each access to a backend asked for."""
    return []


@pytest.fixture
def fakes(monkeypatch, client_classes: list[type]) -> tuple[FlakyRedis, FakePg]:
    wired = wire_store(monkeypatch)
    for module in (pool_module, connection_cache):
        monkeypatch.setattr(module, "client_ctx", _recorded(module.client_ctx, client_classes))
    return wired


def _recorded(client_ctx: Callable[..., Any], classes: list[type]) -> Callable[..., Any]:
    """``client_ctx``, the client class of each opening appended to ``classes``."""

    def opening(client_cls: type, *args: Any, **kwargs: Any) -> Any:
        classes.append(client_cls)
        return client_ctx(client_cls, *args, **kwargs)

    return opening


# -- De-tenant ---------------------------------------------------------------


def test_token_store_get_keyed_on_connection_id():
    assert issubclass(RedisPgConnectorTokenStore, ConnectorTokenStore)
    # ``get`` keys on connection_id alone (self + one positional); its other
    # parameters are keyword-only flags of the read — never a tenant discriminator.
    sig = inspect.signature(RedisPgConnectorTokenStore.get)
    positional = [n for n, p in sig.parameters.items() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    assert positional == ["self", "connection_id"]
    assert {n for n, p in sig.parameters.items() if p.kind is p.KEYWORD_ONLY} == {"include_expired", "durable"}


def test_redis_key_has_no_tenant_segment():
    assert RedisPgConnectorTokenStore()._cache.key(CID) == f"connectors:rec:{CID}"


async def test_put_sql_keys_by_connection_id_only(fakes):
    _, pg = fakes

    await RedisPgConnectorTokenStore().put(stored(CID), create_only=True)

    insert_sql, params = pg.executed[-1]
    assert params[0] == CID
    assert "client_name" not in insert_sql
    assert "ON CONFLICT (connection_id)" in insert_sql


# -- Round-trip --------------------------------------------------------------


async def test_round_trip_by_connection_id(fakes):
    redis, pg = fakes
    store = RedisPgConnectorTokenStore()
    connection = stored(CID, b"\x00\x01encrypted-blob")

    await store.put(connection, create_only=True)
    assert (await redis.entry(CID))[b"blob"] == connection.blob
    assert await store.get(CID) == connection

    # A delete drops the durable row and leaves a version-only tombstone over the cache entry, so a
    # racing read cannot resurrect it.
    await store.delete(CID)
    assert b"blob" not in await redis.entry(CID)
    delete_sql, delete_params = pg.executed[-1]
    assert delete_sql.startswith("DELETE FROM connector_connections")
    assert "client_name" not in delete_sql
    assert len(delete_params) == 1
    assert await store.get(CID) is None


# -- Pooling -----------------------------------------------------------------


@pytest.mark.usefixtures("fakes")
async def test_store_uses_kit_pooled_clients(client_classes: list[type]):
    store = RedisPgConnectorTokenStore()

    await store.put(stored(CID), create_only=True)
    await store.get(CID)
    await store.live_connections()

    # Every backend touch went through a kit pooled client class.
    assert PostgresClient in client_classes
    assert RedisClient in client_classes
    assert set(client_classes) <= {PostgresClient, RedisClient}


def test_connector_tree_opens_no_raw_clients():
    """No module in the connectors engine constructs a raw psycopg pool, httpx
    client, or fastmcp client — every connection goes through a pooled client."""
    forbidden = (
        "psycopg_pool",
        "AsyncConnectionPool",
        "httpx.AsyncClient(",
        " Client(",
        "(Client(",
    )
    offenders: list[str] = []
    for path in _CONNECTORS_DIR.rglob("*.py"):
        text = path.read_text()
        for needle in forbidden:
            if needle in text:
                offenders.append(f"{path.name}: {needle}")
    assert not offenders, offenders
