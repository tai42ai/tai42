"""End-to-end execution of the routing-table manager's Redis Lua scripts.

``test_redis_manager`` drives a Python re-implementation of ``_PUT_LUA`` / ``_DELETE_LUA``;
this module runs the REAL script text against ``fakeredis[lua]``, so the atomic name-index
step each one carries is exercised, not just a stand-in.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from fakeredis import aioredis
from tai42_kit.clients.testing import client_ctx_yielding
from tai42_kit.time_testing import park_until, wait_reached

from tai42_skeleton.conversations import records as records_module
from tai42_skeleton.conversations.managers import redis_conversations_manager as redis_module
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.record_scripts import _DROP_ROUTE_THREADS_LUA
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import deployment_api_route, lua_redis_serving, serve_record_store_client

_NAMES_KEY = "conversations:route_names"


@pytest.fixture(autouse=True)
def _conversations_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    async with lua_redis_serving(monkeypatch, redis_module) as client:
        serve_record_store_client(monkeypatch, client_ctx_yielding(client))
        yield client


@pytest.fixture
def manager(lua_redis: aioredis.FakeRedis) -> RedisConversationsManager:
    return RedisConversationsManager(ConversationsSettings())


async def test_put_keys_and_indexes_the_row_atomically(manager, lua_redis):
    # A fresh create returns True and the SADD indexes the name; a replace returns False and
    # leaves exactly one index member.
    assert await manager.put_route(deployment_api_route()) is True
    assert await lua_redis.smembers(_NAMES_KEY) == {"chat"}
    assert await lua_redis.get(ConversationsSettings().keyspace.route_key("chat")) is not None

    assert await manager.put_route(deployment_api_route(target_kind="agent", target_name="other")) is False
    assert await lua_redis.smembers(_NAMES_KEY) == {"chat"}
    got = await manager.get_route("chat")
    assert got is not None
    assert got.target_name == "other"


async def test_delete_removes_the_row_and_unindexes_it_atomically(manager, lua_redis):
    keyspace = ConversationsSettings().keyspace
    await manager.put_route(deployment_api_route())
    assert await lua_redis.get(keyspace.route_door_kind_key("chat")) == "api"

    assert await manager.delete_route("chat") is True
    assert await lua_redis.exists(keyspace.route_key("chat")) == 0
    assert await lua_redis.exists(keyspace.route_door_kind_key("chat")) == 0
    assert await lua_redis.smembers(_NAMES_KEY) == set()
    # A second delete removes nothing and says so, and the SREM is harmless on an absent name.
    assert await manager.delete_route("chat") is False


async def test_a_door_flip_is_refused_by_the_write_itself_not_by_an_earlier_count(manager, lua_redis):
    # The refusal is only a guard if the count it decides on cannot move before the write
    # it guards: reading the count a round trip earlier lets a first message open a thread
    # in the window, and the flip lands on top of it. The script reads the stored door and
    # the thread count in the SAME step as the SET.
    from tai42_skeleton.conversations.managers.base_conversations_manager import DoorFlipRefusedError

    settings = ConversationsSettings()
    await manager.put_route(deployment_api_route())
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})

    with pytest.raises(DoorFlipRefusedError) as refused:
        await manager.put_route(
            deployment_api_route(
                door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None
            )
        )

    assert refused.value.from_door == "api:conversations-messages"
    assert refused.value.to_door.startswith("channel:")
    assert refused.value.held == 1
    # Nothing was written: the row still routes exactly as it did.
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.door == "api:conversations-messages"


async def test_the_door_of_a_route_holding_no_thread_is_still_written(manager, lua_redis):
    # The refusal is about orphaning threads, not about the door being immutable.
    await manager.put_route(deployment_api_route())

    assert (
        await manager.put_route(
            deployment_api_route(
                door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None
            )
        )
        is False
    )
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.door.startswith("channel:")


async def test_a_channel_change_on_a_route_holding_threads_is_written(manager, lua_redis):
    # A channel change keeps the door kind, so it orphans no thread and the guard lets it through.
    settings = ConversationsSettings()
    await manager.put_route(
        deployment_api_route(
            door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None
        )
    )
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:+15550002001": 1.0})

    assert (
        await manager.put_route(
            deployment_api_route(
                door="channel:telegram", our_identity="+15550001111", callback_url=None, callback_secret=None
            )
        )
        is False
    )
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.door == "channel:telegram"
    assert await lua_redis.get(settings.keyspace.route_door_kind_key("chat")) == "channel"


async def test_a_route_holding_threads_is_still_editable_on_every_other_field(manager, lua_redis):
    settings = ConversationsSettings()
    await manager.put_route(deployment_api_route())
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})

    assert await manager.put_route(deployment_api_route(target_name="other")) is False
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.target_name == "other"


async def test_a_name_whose_last_route_left_threads_is_taken_with_none_of_them(manager, lua_redis):
    # A delete stopped after the row leaves the thread indexes; the name's next route starts with no thread.
    keyspace = ConversationsSettings().keyspace
    await manager.put_route(deployment_api_route())
    await lua_redis.zadd(keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})
    await lua_redis.zadd(keyspace.thread_index_key("chat", "bridge:chat:alice/user-1"), {"m-1": 1.0})
    await lua_redis.set(keyspace.mode_key("bridge:chat:alice/user-1"), "manual")
    assert await manager.delete_route("chat") is True

    assert await manager.put_route(deployment_api_route(target_name="other")) is True

    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.target_name == "other"
    assert await lua_redis.exists(keyspace.route_threads_key("chat")) == 0
    assert await lua_redis.exists(keyspace.thread_index_key("chat", "bridge:chat:alice/user-1")) == 0
    assert await lua_redis.exists(keyspace.mode_key("bridge:chat:alice/user-1")) == 0


async def test_a_route_written_while_another_put_drops_the_names_left_threads_keeps_its_own(
    manager, lua_redis, monkeypatch
):
    keyspace = ConversationsSettings().keyspace
    thread = "bridge:chat:alice/user-1"
    await lua_redis.zadd(keyspace.route_threads_key("chat"), {thread: 1.0})
    window_read, created = asyncio.Event(), asyncio.Event()
    read = lua_redis.zrange

    async def first_read_parked(*args, **kwargs):
        window = await read(*args, **kwargs)
        if not window_read.is_set():
            window_read.set()
            await park_until(created)
        return window

    monkeypatch.setattr(lua_redis, "zrange", first_read_parked)
    first = asyncio.create_task(manager.put_route(deployment_api_route(target_name="first")))
    await wait_reached(window_read, "the first put's read of the left threads")
    assert await manager.put_route(deployment_api_route(target_name="second")) is True
    await lua_redis.zadd(keyspace.route_threads_key("chat"), {thread: 2.0})
    await lua_redis.zadd(keyspace.thread_index_key("chat", thread), {"m-new": 2.0})
    await lua_redis.set(keyspace.mode_key(thread), "manual")
    created.set()

    assert await first is False
    assert await lua_redis.zrange(keyspace.route_threads_key("chat"), 0, -1) == [thread]
    assert await lua_redis.zrange(keyspace.thread_index_key("chat", thread), 0, -1) == ["m-new"]
    assert await lua_redis.get(keyspace.mode_key(thread)) == "manual"


async def test_a_window_of_threads_is_left_whole_while_a_row_stands_under_the_name(manager, lua_redis):
    keyspace = ConversationsSettings().keyspace
    thread = "bridge:chat:alice/user-1"
    index, mode = keyspace.thread_index_key("chat", thread), keyspace.mode_key(thread)
    await manager.put_route(deployment_api_route())
    await lua_redis.zadd(keyspace.route_threads_key("chat"), {thread: 1.0})
    await lua_redis.zadd(index, {"m-1": 1.0})
    await lua_redis.set(mode, "manual")
    keys = [keyspace.route_key("chat"), keyspace.route_threads_key("chat"), index, mode]

    assert await lua_redis.eval(_DROP_ROUTE_THREADS_LUA, len(keys), *keys, thread) == -1
    assert await lua_redis.exists(*keys) == 4

    await manager.delete_route("chat")
    assert await lua_redis.eval(_DROP_ROUTE_THREADS_LUA, len(keys), *keys, thread) == 1
    assert await lua_redis.exists(*keys) == 0


async def test_a_name_whose_left_threads_cannot_be_cleared_is_not_taken(manager, lua_redis, monkeypatch):
    keyspace = ConversationsSettings().keyspace
    await lua_redis.zadd(keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})

    async def _lost(self, route_name):
        raise ConnectionError("the store dropped the connection")

    with monkeypatch.context() as failing:
        failing.setattr(records_module.ConversationRecordStore, "drop_route_threads", _lost)
        with pytest.raises(ConnectionError):
            await manager.put_route(deployment_api_route())

    assert await manager.get_route("chat") is None


async def test_list_reads_the_index_and_the_rows_in_lockstep(manager, lua_redis):
    await manager.put_route(deployment_api_route("a"))
    await manager.put_route(deployment_api_route("b"))

    listed, unreadable = await manager.list_routes()
    assert set(listed) == {"a", "b"}
    assert unreadable == 0
    assert await lua_redis.smembers(_NAMES_KEY) == {"a", "b"}
