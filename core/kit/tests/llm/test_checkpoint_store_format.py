"""The store-format generation gate: an empty store records the generation, old data is refused at first use."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from tai42_kit.llm.checkpoint import checkpoint as cp
from tai42_kit.llm.checkpoint import checkpoint_provider
from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource
from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry
from tai42_kit.llm.checkpoint.store_format import (
    CHECKPOINT_STORE_FORMAT_GENERATION,
    CheckpointStoreFormatError,
    ensure_store_format,
)
from tai42_kit.llm.checkpoint.stores import redis as redis_store_mod
from tai42_kit.llm.checkpoint.stores.memory import MemoryCheckpointValueStore, MemoryFinishedThreadLedger

from ..env_gated_tiers import require_real_pg  # noqa: TID252 shared across the suite's packages
from ._real_redis import real_redis_url

_METADATA: dict[str, Any] = {"source": "input", "step": 0, "parents": {}}

# The Redis marker value this version records in an empty store.
_REDIS_MARKER = str(CHECKPOINT_STORE_FORMAT_GENERATION).encode()


def _refusal(provider: str, found: str) -> str:
    return (
        f"the {provider} checkpoint store holds data written in an older format (generation {found}, this version "
        f"writes {CHECKPOINT_STORE_FORMAT_GENERATION}); reset the checkpoint store before starting this version"
    )


async def _put_one(saver: Any) -> None:
    config = {"configurable": {"thread_id": f"t-{uuid.uuid4().hex}", "checkpoint_ns": ""}}
    await saver.aput(config, empty_checkpoint(), _METADATA, {})


async def _gate(resource: CheckpointResource) -> None:
    await ensure_store_format(checkpoint_provider(resource.provider), resource)


def test_the_generation_is_six():
    assert CHECKPOINT_STORE_FORMAT_GENERATION == 6


class _FakeStore:
    """The three primitives of a store's marker over plain attributes, counting what the gate calls."""

    name = "fake"

    def __init__(self, recorded: int | None = None, holds: bool = False) -> None:
        self.recorded = recorded
        self.holds = holds
        self.calls: list[str] = []

    async def recorded_generation(self, resource: Any) -> int | None:
        self.calls.append("recorded")
        return self.recorded

    async def record_generation(self, resource: Any, generation: int) -> None:
        self.calls.append("record")
        if self.recorded is None:
            self.recorded = generation

    async def holds_checkpoints(self, resource: Any) -> bool:
        self.calls.append("holds")
        return self.holds


async def test_an_empty_store_records_the_generation():
    store = _FakeStore()
    await ensure_store_format(cast("Any", store), cast("Any", None))
    assert store.recorded == CHECKPOINT_STORE_FORMAT_GENERATION
    assert store.calls == ["recorded", "holds", "record", "recorded"]


async def test_a_store_with_data_and_no_marker_is_refused():
    store = _FakeStore(holds=True)
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await ensure_store_format(cast("Any", store), cast("Any", None))
    assert str(excinfo.value) == _refusal("fake", "none")
    assert "record" not in store.calls


async def test_a_marker_another_process_records_before_its_data_is_read_again():
    class _RacedStore(_FakeStore):
        """A store another process marks, then writes to, between this one's two reads."""

        async def holds_checkpoints(self, resource: Any) -> bool:
            self.recorded, self.holds = CHECKPOINT_STORE_FORMAT_GENERATION, True
            return await super().holds_checkpoints(resource)

    store = _RacedStore()
    await ensure_store_format(cast("Any", store), cast("Any", None))
    assert store.calls == ["recorded", "holds", "recorded"]


async def test_a_newer_generation_is_refused_as_newer():
    newer = CHECKPOINT_STORE_FORMAT_GENERATION + 1
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await ensure_store_format(cast("Any", _FakeStore(recorded=newer, holds=True)), cast("Any", None))
    assert str(excinfo.value) == (
        f"the fake checkpoint store holds data written in a newer format (generation {newer}, this version writes "
        f"{CHECKPOINT_STORE_FORMAT_GENERATION}); run the newer version that wrote it"
    )


@pytest.mark.parametrize("found", [1, 2, 3, CHECKPOINT_STORE_FORMAT_GENERATION - 1])
async def test_another_generation_is_refused(found):
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await ensure_store_format(cast("Any", _FakeStore(recorded=found, holds=True)), cast("Any", None))
    assert str(excinfo.value) == _refusal("fake", str(found))


async def test_a_marked_store_with_data_proceeds():
    store = _FakeStore(recorded=CHECKPOINT_STORE_FORMAT_GENERATION, holds=True)
    await ensure_store_format(cast("Any", store), cast("Any", None))
    assert store.calls == ["recorded"]


async def test_the_in_process_store_always_passes():
    from langgraph.checkpoint.memory import InMemorySaver

    resource = CheckpointResource("memory", InMemorySaver(), MemoryFinishedThreadLedger(), MemoryCheckpointValueStore())
    await ensure_store_format(checkpoint_provider("memory"), resource)


# --------------------------------------------------------------------------- #
# sqlite
# --------------------------------------------------------------------------- #
@pytest.fixture
async def sqlite_store(tmp_path) -> AsyncIterator[tuple[Any, CheckpointResource]]:
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    resource, close = await checkpoint_provider("sqlite").open(str(tmp_path / "store.db"))
    try:
        yield AsyncSqliteSaver(resource.handle.conn), resource
    finally:
        await close()


async def _sqlite_marker(conn: Any) -> int | None:
    async with conn.execute("SELECT generation FROM tai42_checkpoint_format WHERE id = 1") as cursor:
        row = await cursor.fetchone()
    return None if row is None else row[0]


async def test_sqlite_empty_store_records_the_generation(sqlite_store):
    _saver, resource = sqlite_store
    await _gate(resource)
    await _gate(resource)
    assert await _sqlite_marker(resource.handle.conn) == CHECKPOINT_STORE_FORMAT_GENERATION


async def test_sqlite_data_without_a_marker_is_refused(sqlite_store):
    saver, resource = sqlite_store
    await _put_one(saver)
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("sqlite", "none")


async def test_sqlite_another_generation_is_refused(sqlite_store):
    _saver, resource = sqlite_store
    await _gate(resource)
    await resource.handle.conn.execute("UPDATE tai42_checkpoint_format SET generation = 1")
    await resource.handle.conn.commit()
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("sqlite", "1")


async def test_sqlite_a_generation_two_store_is_refused(sqlite_store):
    _saver, resource = sqlite_store
    await _gate(resource)
    await resource.handle.conn.execute("UPDATE tai42_checkpoint_format SET generation = 2")
    await resource.handle.conn.commit()
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("sqlite", "2")


async def test_sqlite_a_generation_three_store_is_refused(sqlite_store):
    saver, resource = sqlite_store
    await _gate(resource)
    await _put_one(saver)
    await resource.handle.conn.execute("UPDATE tai42_checkpoint_format SET generation = 3")
    await resource.handle.conn.commit()
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("sqlite", "3")


async def test_sqlite_marked_store_with_data_proceeds(sqlite_store):
    saver, resource = sqlite_store
    await _gate(resource)
    await _put_one(saver)
    await _gate(resource)


# --------------------------------------------------------------------------- #
# postgres — a throwaway database per test
# --------------------------------------------------------------------------- #
@pytest.fixture
async def postgres_store() -> AsyncIterator[tuple[Any, CheckpointResource]]:
    require_real_pg("the Postgres saver's stored format")
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection, sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from tai42_kit.clients.impl.postgres import open_dedicated_pool
    from tai42_kit.db import database_settings
    from tai42_kit.llm._langgraph_postgres import LANGGRAPH_CONNECTION_KWARGS

    admin_dsn = database_settings("default").pg_dsn
    name = f"tai42_kit_format_{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(admin_dsn, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    info = conninfo_to_dict(admin_dsn)
    info["dbname"] = name
    pool = await open_dedicated_pool(
        make_conninfo("", **info), role="test", connection_kwargs=dict(LANGGRAPH_CONNECTION_KWARGS)
    )
    try:
        saver = AsyncPostgresSaver(cast("Any", pool))
        await saver.setup()
        yield saver, CheckpointResource("postgres", pool, MemoryFinishedThreadLedger(), MemoryCheckpointValueStore())
    finally:
        await pool.close()
        async with await AsyncConnection.connect(admin_dsn, autocommit=True) as admin:
            await admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


integration = pytest.mark.integration


@integration
async def test_postgres_empty_store_records_the_generation(postgres_store):
    from tai42_kit.llm.checkpoint import postgres_store as pg_store

    _saver, resource = postgres_store
    await _gate(resource)
    assert await pg_store.read_format_generation(resource.handle) == CHECKPOINT_STORE_FORMAT_GENERATION


@integration
async def test_postgres_data_without_a_marker_is_refused(postgres_store):
    saver, resource = postgres_store
    await _put_one(saver)
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("postgres", "none")


@integration
async def test_postgres_another_generation_is_refused(postgres_store):
    _saver, resource = postgres_store
    await _gate(resource)
    async with resource.handle.connection() as conn:
        await conn.execute("UPDATE tai42_checkpoint_format SET generation = 1")
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("postgres", "1")


@integration
async def test_postgres_a_generation_three_store_is_refused(postgres_store):
    saver, resource = postgres_store
    await _gate(resource)
    await _put_one(saver)
    async with resource.handle.connection() as conn:
        await conn.execute("UPDATE tai42_checkpoint_format SET generation = 3")
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("postgres", "3")


@integration
async def test_postgres_concurrent_first_builds_converge(postgres_store):
    from tai42_kit.llm.checkpoint import postgres_store as pg_store

    _saver, resource = postgres_store
    await asyncio.gather(*(_gate(resource) for _ in range(4)))
    assert await pg_store.read_format_generation(resource.handle) == CHECKPOINT_STORE_FORMAT_GENERATION


# --------------------------------------------------------------------------- #
# redis — a saver on its own key prefix and a marker key of its own per test
# --------------------------------------------------------------------------- #
@pytest.fixture
async def redis_store(monkeypatch) -> AsyncIterator[tuple[Any, CheckpointResource]]:
    url = real_redis_url()
    from redis.asyncio import Redis as AsyncRedis

    from tai42_kit.llm.checkpoint.redis_saver import GuardedAsyncRedisSaver

    suffix = uuid.uuid4().hex[:12]
    monkeypatch.setattr(redis_store_mod, "REDIS_FORMAT_KEY", f"tai42:checkpoint:format:{suffix}")
    client, search_client = AsyncRedis.from_url(url), AsyncRedis.from_url(url, protocol=3)
    saver = GuardedAsyncRedisSaver(
        redis_client=client,
        search_client=search_client,
        checkpoint_prefix=f"gate{suffix}",
        checkpoint_write_prefix=f"gatew{suffix}",
    )
    cp._guard_saver_serialization(saver, checkpoint_provider("redis"), 65536)
    await saver.asetup()
    handle = redis_store_mod.RedisHandle(saver, client, search_client)
    try:
        yield saver, CheckpointResource("redis", handle, MemoryFinishedThreadLedger(), MemoryCheckpointValueStore())
    finally:
        await client.delete(redis_store_mod.REDIS_FORMAT_KEY)
        await saver.checkpoints_index.delete(drop=True)
        await saver.checkpoint_writes_index.delete(drop=True)
        await search_client.aclose()
        await client.aclose()


@integration
async def test_redis_empty_store_records_the_generation(redis_store):
    _saver, resource = redis_store
    await _gate(resource)
    await _gate(resource)
    assert await resource.handle.client.get(redis_store_mod.REDIS_FORMAT_KEY) == _REDIS_MARKER


@integration
async def test_redis_data_without_a_marker_is_refused(redis_store):
    saver, resource = redis_store
    await _put_one(saver)
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("redis", "none")


@integration
async def test_redis_another_generation_is_refused(redis_store):
    _saver, resource = redis_store
    await resource.handle.client.set(redis_store_mod.REDIS_FORMAT_KEY, "1")
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("redis", "1")


@integration
async def test_redis_a_generation_three_store_is_refused(redis_store):
    saver, resource = redis_store
    await _put_one(saver)
    await resource.handle.client.set(redis_store_mod.REDIS_FORMAT_KEY, "3")
    with pytest.raises(CheckpointStoreFormatError) as excinfo:
        await _gate(resource)
    assert str(excinfo.value) == _refusal("redis", "3")


@integration
async def test_redis_a_garbage_marker_is_refused(redis_store):
    _saver, resource = redis_store
    await resource.handle.client.set(redis_store_mod.REDIS_FORMAT_KEY, "two")
    with pytest.raises(CheckpointStoreFormatError, match="holds 'two', not a generation"):
        await _gate(resource)


@integration
async def test_redis_concurrent_first_builds_converge(redis_store):
    _saver, resource = redis_store
    await asyncio.gather(*(_gate(resource) for _ in range(4)))
    assert await resource.handle.client.get(redis_store_mod.REDIS_FORMAT_KEY) == _REDIS_MARKER


# --------------------------------------------------------------------------- #
# the gate runs at saver build, once per store, and a refusal closes the resource
# --------------------------------------------------------------------------- #
async def test_the_gate_runs_at_the_first_saver_build_only(monkeypatch):
    seen: list[str] = []

    async def _recording_gate(registration, resource):
        seen.append(registration.name)

    monkeypatch.setattr(cp, "ensure_store_format", _recording_gate)
    registry = checkpoint_registry()
    try:
        assert seen == []  # no saver built, no gate
        await registry.get_checkpointer("memory", None)
        await registry.get_checkpointer("memory", None)
        await registry.ledger("memory", None)
        assert seen == ["memory"]
    finally:
        await registry.close_all()


async def test_a_refused_store_is_closed_and_the_build_fails(monkeypatch, tmp_path):
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as conn:
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        await _put_one(saver)

    closed: list[bool] = []
    registration = checkpoint_provider("sqlite")
    real_open = registration.open

    async def _tracking_open(conn_string):
        resource, cleanup = await real_open(conn_string)

        async def _cleanup():
            closed.append(True)
            await cleanup()

        return resource, _cleanup

    monkeypatch.setattr(registration, "open", _tracking_open)
    with pytest.raises(CheckpointStoreFormatError):
        await cp.create_checkpoint_resource("sqlite", path)
    assert closed == [True]
