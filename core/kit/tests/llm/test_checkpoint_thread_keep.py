"""The one keep of a waiting thread: every key it holds lives as long as asked, on the one kind of store that expires
keys. What Redis itself decides runs on a live Redis (see ``_real_redis``)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from tai42_kit.llm.checkpoint import (
    CheckpointProviderFacts,
    UnknownCheckpointProviderError,
    delete_checkpoint_thread,
    keep_checkpoint_thread,
    redis_saver,
    register_checkpoint_provider,
)
from tai42_kit.llm.checkpoint.checkpoint_registry import CheckpointRegistry
from tai42_kit.llm.checkpoint.stores import redis as redis_store
from tai42_kit.settings import reset_all_settings

from ._live_redis_store import AGED_SECONDS, KEY_KINDS, LiveRedisStore, key_kinds, live_redis_store
from .test_checkpoint_providers import _Hooks


# --------------------------------------------------------------------------- #
# Which store is asked, and for what
# --------------------------------------------------------------------------- #
@pytest.fixture
def keyed_store(restored_checkpoint_providers: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """A registered ``native_ttl`` store; the list of what it was opened with and asked to keep."""
    seen: list[tuple[Any, ...]] = []

    @register_checkpoint_provider
    class Keyed(_Hooks):
        name: ClassVar[str] = "keyed-store"
        facts: ClassVar[CheckpointProviderFacts] = CheckpointProviderFacts(
            durable=True, retention="native_ttl", channel_storage="per_checkpoint"
        )

        async def saver_with_waiting(self, resource: Any, waiting_minutes: int) -> Any:
            raise NotImplementedError

        async def keep_thread(self, resource: Any, thread_id: str, until: datetime) -> None:
            if thread_id == "unreachable":
                raise ConnectionError("the store is down")
            seen.append((resource, thread_id, until))

    async def _resource(self: Any, provider: str, conn_string: str | None) -> Any:
        return provider, conn_string

    monkeypatch.setattr(CheckpointRegistry, "resource", _resource)
    return seen


async def test_the_store_named_is_asked_to_keep_the_thread(keyed_store: list[tuple[Any, ...]]) -> None:
    until = datetime(2031, 1, 2, tzinfo=UTC)
    await keep_checkpoint_thread("t1", until=until, provider="keyed-store", conn_string="keyed://here")
    assert keyed_store == [(("keyed-store", "keyed://here"), "t1", until)]


async def test_an_unnamed_store_is_the_deployments(
    keyed_store: list[tuple[Any, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT", "keyed-store")
    monkeypatch.setenv("LLM_PROVIDER_CHECKPOINT_CONN_STRING", "keyed://deployment")
    reset_all_settings()
    until = datetime(2031, 1, 2, tzinfo=UTC)
    try:
        await keep_checkpoint_thread("t1", until=until)
    finally:
        monkeypatch.undo()
        reset_all_settings()
    assert keyed_store == [(("keyed-store", "keyed://deployment"), "t1", until)]


async def test_a_store_error_propagates(keyed_store: list[tuple[Any, ...]]) -> None:
    with pytest.raises(ConnectionError, match="the store is down"):
        await keep_checkpoint_thread("unreachable", until=datetime.now(UTC), provider="keyed-store")


@pytest.mark.parametrize("provider", ["postgres", "sqlite", "memory"])
async def test_a_store_whose_threads_never_expire_by_themselves_is_not_opened(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    async def _opened(self: Any, provider: str, conn_string: str | None) -> Any:
        raise AssertionError(f"{provider} was opened")

    monkeypatch.setattr(CheckpointRegistry, "resource", _opened)
    await keep_checkpoint_thread("t1", until=datetime.now(UTC), provider=provider)


async def test_an_unknown_store_is_refused() -> None:
    with pytest.raises(UnknownCheckpointProviderError):
        await keep_checkpoint_thread("t1", until=datetime.now(UTC), provider="cassandra")


async def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="a checkpoint store time must be timezone-aware"):
        await keep_checkpoint_thread("t1", until=datetime(2031, 1, 2), provider="redis")


# --------------------------------------------------------------------------- #
# On a live Redis
# --------------------------------------------------------------------------- #
@pytest.fixture
async def store(noop_monitoring: None) -> AsyncIterator[LiveRedisStore]:
    async with live_redis_store() as opened:
        yield opened


@pytest.fixture
def thread_id() -> str:
    return f"keep-{uuid.uuid4().hex}"


@pytest.mark.integration
async def test_every_key_of_every_namespace_gets_the_new_life(store: LiveRedisStore, thread_id: str) -> None:
    await store.write(thread_id, value="top")
    await store.write(thread_id, "body:1|inner:2", value="nested")
    aged = await store.age(thread_id)
    assert key_kinds(aged) == KEY_KINDS
    assert max(aged.values()) <= AGED_SECONDS

    until = await store.keep(thread_id, timedelta(days=2))

    kept = await store.ttls(thread_id)
    assert kept.keys() == aged.keys()
    for key in kept:
        assert await store.client.expiretime(key) >= until.timestamp(), key
    await store.saver.adelete_thread(thread_id)


@pytest.mark.integration
async def test_a_shorter_time_changes_no_life_and_a_key_kept_for_ever_stays_so(
    store: LiveRedisStore, thread_id: str
) -> None:
    await store.write(thread_id)
    persistent, *_ = sorted(await store.ttls(thread_id))
    await store.client.persist(persistent)
    before = {key: await store.client.expiretime(key) for key in await store.ttls(thread_id)}

    await store.keep(thread_id, timedelta(minutes=1))
    await store.keep(thread_id, timedelta(minutes=-1))

    assert {key: await store.client.expiretime(key) for key in await store.ttls(thread_id)} == before
    assert before[persistent] == -1
    await store.saver.adelete_thread(thread_id)


@pytest.mark.integration
async def test_a_thread_the_store_does_not_hold_stays_absent(store: LiveRedisStore, thread_id: str) -> None:
    await store.keep(thread_id, timedelta(days=2))
    assert await store.ttls(thread_id) == {}


@pytest.mark.integration
async def test_a_thread_past_the_librarys_own_search_limit_is_listed_kept_and_deleted_whole(
    store: LiveRedisStore, thread_id: str
) -> None:
    saved = await store.write(thread_id, writes=20_000)
    aged = await store.age(thread_id)
    assert len(aged) > 20_000
    assert await store.listed(thread_id) == [(thread_id, saved["configurable"]["checkpoint_id"])]
    await store.keep(thread_id, timedelta(days=2))
    kept = await store.ttls(thread_id)
    assert kept.keys() == aged.keys()
    assert min(kept.values()) > AGED_SECONDS
    await delete_checkpoint_thread(store.saver, thread_id, provider="redis")
    assert await store.ttls(thread_id) == {}


@pytest.mark.integration
async def test_every_key_is_kept_where_the_server_cuts_a_search_short(store: LiveRedisStore, thread_id: str) -> None:
    await store.write(thread_id, writes=8_000)
    aged = await store.age(thread_id)
    limit = (await store.client.config_get("search-timeout"))["search-timeout"]
    await store.client.config_set("search-timeout", 1)
    try:
        await store.keep(thread_id, timedelta(days=2))
    finally:
        await store.client.config_set("search-timeout", limit)
    kept = await store.ttls(thread_id)
    assert kept.keys() == aged.keys()
    assert min(kept.values()) > AGED_SECONDS
    await store.saver.adelete_thread(thread_id)


@pytest.mark.integration
async def test_every_page_of_checkpoints_and_values_is_kept(
    store: LiveRedisStore, thread_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_saver, "_THREAD_PAGE", 2)
    monkeypatch.setattr(redis_store, "_DIGEST_BATCH", 2)
    for index in range(5):
        await store.write(thread_id, f"ns:{index}", value=index)
    aged = await store.age(thread_id)
    assert len([key for key in aged if key.startswith(redis_store.REDIS_VALUE_KEY_PREFIX)]) == 5
    await store.keep(thread_id, timedelta(days=2))
    kept = await store.ttls(thread_id)
    assert kept.keys() == aged.keys()
    assert min(kept.values()) > AGED_SECONDS
    await store.saver.adelete_thread(thread_id)


@pytest.mark.integration
async def test_a_page_is_kept_before_the_next_one_is_read(
    store: LiveRedisStore, thread_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(redis_saver, "_THREAD_PAGE", 2)
    for index in range(6):
        await store.write(thread_id, f"ns:{index}", value=index)
    aged = await store.age(thread_id)
    documents = store.resource.handle.saver.checkpoints_index
    paginate: Callable[..., AsyncIterator[Any]] = documents.paginate

    async def _slow(query: Any, page_size: int) -> AsyncIterator[Any]:
        first = True
        async for page in paginate(query, page_size=page_size):
            if first:
                for document in page:
                    await store.client.pexpire(document["id"], 300)
            yield page
            if first:
                await asyncio.sleep(0.5)
            first = False

    monkeypatch.setattr(documents, "paginate", _slow)
    await store.keep(thread_id, timedelta(days=2))
    kept = await store.ttls(thread_id)
    assert kept.keys() == aged.keys()
    assert min(kept.values()) > AGED_SECONDS
    await store.saver.adelete_thread(thread_id)


class _Told(TypedDict, total=False):
    first: str
    second: str


def _ask_first(state: _Told) -> _Told:
    return {"first": interrupt("one")}


def _ask_second(state: _Told) -> _Told:
    return {"second": interrupt("two")}


def _asks_twice_below_the_top() -> Any:
    """A graph whose one step is a nested graph that asks twice: its second park writes the nested namespace alone."""
    body = StateGraph(_Told)
    body.add_node("one", _ask_first)
    body.add_node("two", _ask_second)
    body.add_edge(START, "one")
    body.add_edge("one", "two")
    body.add_edge("two", END)
    top = StateGraph(_Told)
    top.add_node("body", body.compile())
    top.add_edge(START, "body")
    top.add_edge("body", END)
    return top


@pytest.mark.integration
async def test_a_run_whose_early_keys_aged_is_resumed_after_they_would_have_expired(
    store: LiveRedisStore, thread_id: str
) -> None:
    graph = _asks_twice_below_the_top().compile(checkpointer=store.saver)
    config: Any = {"configurable": {"thread_id": thread_id}}
    await graph.ainvoke({}, config)
    await store.age(thread_id, 2)
    await graph.ainvoke(Command(resume="1"), config)
    assert min((await store.ttls(thread_id)).values()) <= 2

    await store.keep(thread_id, timedelta(days=2))
    await asyncio.sleep(2.5)

    assert await graph.ainvoke(Command(resume="2"), config) == {"first": "1", "second": "2"}
    await store.saver.adelete_thread(thread_id)
