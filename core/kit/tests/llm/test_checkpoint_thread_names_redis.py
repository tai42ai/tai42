"""A checkpoint thread on Redis is found under its own name and no other's, whatever characters the name holds. On a
live Redis, whose search index decides it (see ``_real_redis``)."""

from __future__ import annotations

import operator
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from datetime import timedelta
from typing import Annotated, Any, TypedDict

import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.graph import END, START, StateGraph

from tai42_kit.llm.checkpoint import delete_checkpoint_thread

from ._live_redis_store import AGED_SECONDS, KEY_KINDS, NAMED_BESIDE, LiveRedisStore, key_kinds, live_redis_store, named
from .conftest import put_checkpoint

pytestmark = pytest.mark.integration

#: The longest stored form of a name the store's index holds, in bytes.
_LIMIT = 4096


@pytest.fixture
async def store(noop_monitoring: None) -> AsyncIterator[LiveRedisStore]:
    async with live_redis_store() as opened:
        yield opened


@pytest.fixture
def token() -> str:
    return uuid.uuid4().hex


def _config(thread_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}


def _id(config: dict[str, Any]) -> str:
    return config["configurable"]["checkpoint_id"]


@pytest.mark.parametrize(("template", "beside"), NAMED_BESIDE.values(), ids=NAMED_BESIDE)
async def test_a_thread_is_listed_kept_and_deleted_by_its_name_alone(
    store: LiveRedisStore, token: str, template: str, beside: list[str]
) -> None:
    name, neighbours = named(template, token), [named(other, token) for other in beside]
    saved = {other: _id(await store.write(other)) for other in neighbours}
    others = await store.age(token)
    mine = _id(await store.write(name))
    await store.age(token)

    assert await store.listed(name) == [(name, mine)]
    for other in neighbours:
        assert await store.listed(other) == [(other, saved[other])]

    await store.keep(name, timedelta(days=2))
    lives = await store.ttls(token)
    kept = {key for key, life in lives.items() if life > AGED_SECONDS}
    assert kept == lives.keys() - others.keys()
    assert key_kinds(dict.fromkeys(kept, 0)) == KEY_KINDS

    await delete_checkpoint_thread(store.saver, name, provider="redis")
    assert (await store.ttls(token)).keys() == others.keys()
    assert await store.saver.aget_tuple(_config(name)) is None
    for other in neighbours:
        read = await store.saver.aget_tuple(_config(other))
        assert read is not None
        assert read.config["configurable"]["thread_id"] == other
        await delete_checkpoint_thread(store.saver, other, provider="redis")


@pytest.mark.parametrize(("template", "beside"), NAMED_BESIDE.values(), ids=NAMED_BESIDE)
async def test_a_prune_leaves_the_neighbours_whole(
    store: LiveRedisStore, token: str, template: str, beside: list[str]
) -> None:
    name, neighbours = named(template, token), [named(other, token) for other in beside]
    for thread in (name, *neighbours):
        await store.write(thread)
    newest = {thread: _id(await store.write(thread)) for thread in (name, *neighbours)}

    await store.saver.aprune([name])

    assert await store.listed(name) == [(name, newest[name])]
    for other in neighbours:
        assert len(await store.listed(other)) == 2
        await store.saver.adelete_thread(other)
    await store.saver.adelete_thread(name)


async def test_the_listing_of_the_whole_store_names_each_thread_as_its_caller_did(
    store: LiveRedisStore, token: str
) -> None:
    names = {named(template, token) for template, _beside in NAMED_BESIDE.values()}
    for name in names:
        await store.write(name)
    async with aclosing(store.saver.alist(None)) as tuples:
        listed = {tup.config["configurable"]["thread_id"] async for tup in tuples}
    assert {name for name in listed if token in name} == names
    for name in names:
        await store.saver.adelete_thread(name)


async def test_every_config_read_back_carries_the_callers_name(store: LiveRedisStore, token: str) -> None:
    name = f"Order,{token}"
    first, previous = await put_checkpoint(store.saver, _config(name), None, {"v": 1}, {"v": "1"})
    second, _ = await put_checkpoint(store.saver, first, previous, {"v": 2}, {"v": "2"})
    read = await store.saver.aget_tuple(_config(name))
    filtered = [tup async for tup in store.saver.alist(None, filter={"thread_id": name})]
    assert [first, second] == [
        {"configurable": {**_config(name)["configurable"], "checkpoint_id": _id(c)}} for c in (first, second)
    ]
    assert (read.config, read.parent_config) == (second, first)
    assert [(tup.config, tup.parent_config) for tup in filtered] == [(second, first), (first, None)]
    await store.saver.adelete_thread(name)


async def test_an_unchanged_channel_keeps_the_parents_stored_form(store: LiveRedisStore, token: str) -> None:
    config = _config(f"Order,{token}")
    saved, previous = await put_checkpoint(store.saver, config, None, {"v": "stored"}, {"v": "1"})
    await put_checkpoint(store.saver, saved, previous, {"v": "given again"}, {})
    assert (await store.saver.aget_tuple(config)).checkpoint["channel_values"] == {"v": "stored"}
    await store.saver.adelete_thread(config["configurable"]["thread_id"])


class _Seen(TypedDict):
    seen: Annotated[list[str], operator.add]


def _ran(state: _Seen) -> _Seen:
    return {"seen": ["ran"]}


async def test_a_graph_restarted_on_a_deleted_thread_starts_empty(store: LiveRedisStore, token: str) -> None:
    builder = StateGraph(_Seen)
    builder.add_node("run", _ran)
    builder.add_edge(START, "run")
    builder.add_edge("run", END)
    graph = builder.compile(checkpointer=store.saver)
    config: Any = {"configurable": {"thread_id": f"order,{token}"}}
    await graph.ainvoke({"seen": ["first"]}, config)
    await delete_checkpoint_thread(store.saver, f"order,{token}", provider="redis")
    assert (await graph.ainvoke({"seen": ["second"]}, config))["seen"] == ["second", "ran"]
    await store.saver.adelete_thread(f"order,{token}")


def _filled(token: str, character: str, stored_bytes: int, limit: int) -> str:
    """A name of ``character``, each ``stored_bytes`` long once stored, whose stored form is ``limit`` bytes."""
    whole, left = divmod(limit - len(token), stored_bytes)
    return token + character * whole + "a" * left


@pytest.mark.parametrize(("character", "stored_bytes"), [("a", 1), (",", 3), ("é", 6)])
async def test_a_name_at_the_limit_is_stored_and_deleted(
    store: LiveRedisStore, token: str, character: str, stored_bytes: int
) -> None:
    name = _filled(token, character, stored_bytes, _LIMIT)
    saved = await store.write(name)
    assert await store.listed(name) == [(name, _id(saved))]
    await delete_checkpoint_thread(store.saver, name, provider="redis")
    assert await store.ttls(token) == {}


@pytest.mark.parametrize("over", [1, 100_000])
@pytest.mark.parametrize(("character", "stored_bytes"), [("a", 1), (",", 3), ("é", 6)])
async def test_a_name_over_the_limit_is_refused_at_its_writes_and_never_blocks_a_delete(
    store: LiveRedisStore, token: str, character: str, stored_bytes: int, over: int
) -> None:
    from tai42_kit.llm.checkpoint.redis_thread_name import CheckpointThreadNameError

    name = _filled(token, character, stored_bytes, _LIMIT + over)
    with pytest.raises(CheckpointThreadNameError, match=f"{_LIMIT + over} bytes"):
        await put_checkpoint(store.saver, _config(name), None, {"v": 1}, {"v": "1"})
    config = {"configurable": {**_config(name)["configurable"], "checkpoint_id": empty_checkpoint()["id"]}}
    with pytest.raises(CheckpointThreadNameError, match=f"{_LIMIT + over} bytes"):
        await store.saver.aput_writes(config, [("v", 1)], task_id="task-1")

    assert await store.listed(name) == []
    await store.keep(name, timedelta(days=2))
    await store.saver.aprune([name])
    await delete_checkpoint_thread(store.saver, name, provider="redis")
    assert await store.ttls(token) == {}
