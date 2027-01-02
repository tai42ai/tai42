"""CheckpointRegistry: per-key resource caching, singleton-per-loop, usable-across-loops,
and the saver views kept per waiting.
"""

import asyncio
from typing import Any

import pytest

from tai42_kit.llm.checkpoint.checkpoint_registry import CheckpointRegistry


async def test_registry_caches_resource_per_key(monkeypatch):
    creates = []

    async def _fake_create(provider, conn_string):
        creates.append((provider, conn_string))
        return (f"res-{conn_string}", lambda: None)

    monkeypatch.setattr("tai42_kit.llm.checkpoint.checkpoint_registry.create_checkpoint_resource", _fake_create)
    monkeypatch.setattr(
        "tai42_kit.llm.checkpoint.checkpoint_registry.get_saver_from_resource",
        lambda provider, resource: resource,
    )

    reg = CheckpointRegistry()
    a = await reg.get_checkpointer("memory", "c1")
    b = await reg.get_checkpointer("memory", "c1")
    c = await reg.get_checkpointer("memory", "c2")
    assert a == b == "res-c1"
    assert c == "res-c2"
    # c1 built once (cached on second call); c2 separate.
    assert creates == [("memory", "c1"), ("memory", "c2")]


async def test_get_after_close_closes_new_resource_and_raises(monkeypatch):
    # A get that finishes creating its resource after close_all() must not
    # register (leak) it: it closes the freshly-opened resource and fails loudly.
    closed = []

    async def _closer():
        closed.append(True)

    async def _fake_create(provider, conn_string):
        return (object(), _closer)

    monkeypatch.setattr("tai42_kit.llm.checkpoint.checkpoint_registry.create_checkpoint_resource", _fake_create)

    reg = CheckpointRegistry()
    await reg.close_all()
    with pytest.raises(RuntimeError, match="CheckpointRegistry is closed"):
        await reg.get_checkpointer("memory", "c1")
    assert closed == [True]
    assert reg._resources == {}


async def test_registry_concurrent_first_use_creates_once(monkeypatch):
    import asyncio

    creates = []

    async def _slow_create(provider, conn_string):
        creates.append(conn_string)
        await asyncio.sleep(0.01)  # hold the create lock so the sibling waits
        return ("res", lambda: None)

    monkeypatch.setattr("tai42_kit.llm.checkpoint.checkpoint_registry.create_checkpoint_resource", _slow_create)
    monkeypatch.setattr(
        "tai42_kit.llm.checkpoint.checkpoint_registry.get_saver_from_resource",
        lambda provider, resource: resource,
    )

    reg = CheckpointRegistry()
    a, b = await asyncio.gather(reg.get_checkpointer("memory", "c"), reg.get_checkpointer("memory", "c"))
    # The second caller wakes after the lock and sees the cached resource — the
    # double-checked guard prevents a second create.
    assert a == b == "res"
    assert creates == ["c"]


def test_checkpoint_registry_singleton_per_loop():
    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry

    async def _pair():
        return checkpoint_registry(), checkpoint_registry()

    a, b = asyncio.run(_pair())
    assert a is b  # one registry per loop
    c, d = asyncio.run(_pair())
    assert c is d
    assert c is not a  # a second loop gets its own registry


def test_checkpoint_registry_usable_across_event_loops(monkeypatch):
    # A registry created and used in one event loop must not poison later
    # loops: each asyncio.run gets its own registry, so no loop-bound
    # asyncio.Lock or resource is reused across loops.
    creates = []

    async def _fake_create(provider, conn_string):
        creates.append((provider, conn_string))
        return (f"res-{conn_string}", None)

    monkeypatch.setattr("tai42_kit.llm.checkpoint.checkpoint_registry.create_checkpoint_resource", _fake_create)
    monkeypatch.setattr(
        "tai42_kit.llm.checkpoint.checkpoint_registry.get_saver_from_resource",
        lambda provider, resource: resource,
    )

    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry

    async def _use(conn):
        return await checkpoint_registry().get_checkpointer("memory", conn)

    assert asyncio.run(_use("c1")) == "res-c1"
    # The second loop must not trip over asyncio primitives bound to the first.
    assert asyncio.run(_use("c2")) == "res-c2"
    assert creates == [("memory", "c1"), ("memory", "c2")]


async def test_checkpoint_registry_accessor_rebuilds_after_close_all():
    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry

    reg = checkpoint_registry()
    await reg.close_all()
    # close_all() must not brick the accessor: the next call builds a fresh,
    # open registry instead of returning the closed one.
    fresh = checkpoint_registry()
    assert fresh is not reg
    assert fresh._closed is False


# --------------------------------------------------------------------------- #
# A declared retention: a saver view per waiting value on a native-TTL store
# --------------------------------------------------------------------------- #
class _FakeResource:
    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.handle = object()


@pytest.fixture
def views(monkeypatch):
    from tai42_kit.llm.checkpoint import checkpoint_registry as reg_mod
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_WAITING_MINUTES", "600")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_RETENTION_FINISHED_MINUTES", "120")
    reset_all_settings()
    built: list[tuple[object, int]] = []

    async def _fake_create(provider, conn_string):
        return (_FakeResource(provider), None)

    async def _fake_view(provider, resource, waiting_minutes):
        built.append((resource, waiting_minutes))
        return ("view", resource, waiting_minutes)

    monkeypatch.setattr(reg_mod, "create_checkpoint_resource", _fake_create)
    monkeypatch.setattr(reg_mod, "create_saver_with_waiting", _fake_view)
    monkeypatch.setattr(reg_mod, "get_saver_from_resource", lambda provider, resource: ("handle", resource))
    yield built
    reset_all_settings()


async def test_a_declared_waiting_on_redis_gets_a_view_with_that_waiting(views):
    from tai42_kit.llm.checkpoint import ThreadRetention

    reg = CheckpointRegistry()
    view = await reg.get_checkpointer("redis", "c", ThreadRetention(2, 1))
    resource = await reg.resource("redis", "c")
    assert view == ("view", resource, 2)


async def test_the_same_waiting_twice_is_the_same_view_built_once(views):
    from tai42_kit.llm.checkpoint import ThreadRetention

    reg = CheckpointRegistry()
    a = await reg.get_checkpointer("redis", "c", ThreadRetention(2, 1))
    b = await reg.get_checkpointer("redis", "c", ThreadRetention(2, 2))
    c = await reg.get_checkpointer("redis", "c", ThreadRetention(5, 1))
    assert a is b
    assert c is not a
    assert [waiting for _resource, waiting in views] == [2, 5]


async def test_no_retention_and_the_platform_waiting_are_the_resource_handle(views):
    from tai42_kit.llm.checkpoint import ThreadRetention

    reg = CheckpointRegistry()
    resource = await reg.resource("redis", "c")
    assert await reg.get_checkpointer("redis", "c") == ("handle", resource)
    assert await reg.get_checkpointer("redis", "c", None) == ("handle", resource)
    assert await reg.get_checkpointer("redis", "c", ThreadRetention(600, 30)) == ("handle", resource)
    assert views == []


@pytest.mark.parametrize("provider", ["postgres", "sqlite", "memory"])
async def test_a_store_without_native_ttl_returns_the_same_saver_for_any_retention(views, provider):
    from tai42_kit.llm.checkpoint import ThreadRetention

    reg = CheckpointRegistry()
    resource = await reg.resource(provider, "c")
    assert await reg.get_checkpointer(provider, "c", ThreadRetention(2, 1)) == ("handle", resource)
    assert views == []


async def test_the_views_go_with_close_all(views):
    from tai42_kit.llm.checkpoint import ThreadRetention

    reg = CheckpointRegistry()
    await reg.get_checkpointer("redis", "c", ThreadRetention(2, 1))
    assert reg.has_live_resources is True
    await reg.close_all()
    assert reg.has_live_resources is False


async def test_a_saver_with_its_own_waiting_needs_a_store_kept_by_key_ttl():
    from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource, create_saver_with_waiting
    from tai42_kit.llm.checkpoint.stores.memory import MemoryCheckpointValueStore, MemoryFinishedThreadLedger

    resource = CheckpointResource("memory", object(), MemoryFinishedThreadLedger(), MemoryCheckpointValueStore())
    with pytest.raises(NotImplementedError, match="the 'memory' checkpoint provider has no saver with its own waiting"):
        await create_saver_with_waiting("memory", resource, 2)


async def test_a_saver_with_its_own_waiting_refuses_a_resource_of_another_store():
    from tai42_kit.llm.checkpoint.checkpoint import CheckpointResource, create_saver_with_waiting
    from tai42_kit.llm.checkpoint.stores.memory import MemoryCheckpointValueStore, MemoryFinishedThreadLedger

    resource = CheckpointResource("memory", object(), MemoryFinishedThreadLedger(), MemoryCheckpointValueStore())
    with pytest.raises(ValueError, match="of provider 'memory' cannot serve provider 'redis'"):
        await create_saver_with_waiting("redis", resource, 2)


# --------------------------------------------------------------------------- #
# The store a caller names, and the deployment's address
# --------------------------------------------------------------------------- #
@pytest.fixture
def deployment(monkeypatch):
    """A deployment on Postgres at an address of its own."""
    from tai42_kit.settings import reset_all_settings

    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "postgres")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", "postgresql://own/db")
    reset_all_settings()
    yield
    reset_all_settings()


@pytest.mark.parametrize(
    ("provider", "conn_string", "store"),
    [
        (None, None, ("postgres", "postgresql://own/db")),
        ("postgres", None, ("postgres", "postgresql://own/db")),
        ("redis", None, ("redis", None)),
        ("redis", "redis://given/0", ("redis", "redis://given/0")),
        (None, "postgresql://given/db", ("postgres", "postgresql://given/db")),
    ],
)
def test_the_deployments_address_goes_to_its_own_store_alone(deployment, provider, conn_string, store):
    from tai42_kit.llm.checkpoint.checkpoint_registry import configured_store

    assert configured_store(provider, conn_string) == store


# --------------------------------------------------------------------------- #
# The in-memory store lives as long as the process
# --------------------------------------------------------------------------- #
@pytest.mark.usefixtures("noop_monitoring")
async def test_an_in_memory_thread_outlives_a_settings_reload():
    from langgraph.checkpoint.base import empty_checkpoint

    from tai42_kit.client_epoch import advance_client_epoch
    from tai42_kit.llm.checkpoint.checkpoint_registry import checkpoint_registry

    config: Any = {"configurable": {"thread_id": "kept", "checkpoint_ns": ""}}
    before = checkpoint_registry()
    saver = await before.get_checkpointer("memory", None)
    await saver.aput(config, empty_checkpoint(), {"source": "input", "step": 0, "parents": {}}, {})
    try:
        advance_client_epoch()
        await before.close_all()
        after = checkpoint_registry()
        assert after is not before
        assert await (await after.get_checkpointer("memory", None)).aget_tuple(config) is not None
    finally:
        await saver.adelete_thread("kept")
