"""End-to-end execution of the routing-table manager's Redis Lua scripts.

``test_redis_manager`` drives a Python re-implementation of ``_PUT_LUA`` / ``_DELETE_LUA``;
this module runs the REAL script text against ``fakeredis[lua]``, so the atomic name-index
step each one carries is exercised, not just a stand-in.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fakeredis import aioredis
from tai42_contract.conversations import ConversationRoute, ConversationRouteBody

from tai42_skeleton.conversations.managers import redis_conversations_manager as redis_module
from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager
from tai42_skeleton.conversations.settings import ConversationsSettings

_NAMES_KEY = "conversations:route_names"


@pytest.fixture(autouse=True)
def _conversations_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", "redis://localhost:1/0")


@pytest.fixture
async def lua_redis(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aioredis.FakeRedis]:
    client = aioredis.FakeRedis(decode_responses=True)

    @asynccontextmanager
    async def fake_client_ctx(client_cls, settings=None, **kwargs):
        yield client

    monkeypatch.setattr(redis_module, "client_ctx", fake_client_ctx)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def manager(lua_redis: aioredis.FakeRedis) -> RedisConversationsManager:
    return RedisConversationsManager(ConversationsSettings())


def _api_route(name: str = "chat", **over: Any) -> ConversationRoute:
    fields: dict[str, Any] = {
        "route_name": name,
        "door": "api:conversations-messages",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "callback_url": "https://example.com/cb",
        "runs_as_fingerprint": "fp-1",
        "callback_secret": "sec-1",
    }
    fields.update(over)
    return ConversationRouteBody.model_validate({"owner": "deployment", **fields}).root


async def test_put_keys_and_indexes_the_row_atomically(manager, lua_redis):
    # A fresh create returns True and the SADD indexes the name; a replace returns False and
    # leaves exactly one index member.
    assert await manager.put_route(_api_route()) is True
    assert await lua_redis.smembers(_NAMES_KEY) == {"chat"}
    assert await lua_redis.get(ConversationsSettings().keyspace.route_key("chat")) is not None

    assert await manager.put_route(_api_route(target_kind="agent", target_name="other")) is False
    assert await lua_redis.smembers(_NAMES_KEY) == {"chat"}
    got = await manager.get_route("chat")
    assert got is not None
    assert got.target_name == "other"


async def test_delete_removes_the_row_and_unindexes_it_atomically(manager, lua_redis):
    keyspace = ConversationsSettings().keyspace
    await manager.put_route(_api_route())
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
    await manager.put_route(_api_route())
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})

    with pytest.raises(DoorFlipRefusedError) as refused:
        await manager.put_route(
            _api_route(door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None)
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
    await manager.put_route(_api_route())

    assert (
        await manager.put_route(
            _api_route(door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None)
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
        _api_route(door="channel:twilio", our_identity="+15550001111", callback_url=None, callback_secret=None)
    )
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:+15550002001": 1.0})

    assert (
        await manager.put_route(
            _api_route(door="channel:telegram", our_identity="+15550001111", callback_url=None, callback_secret=None)
        )
        is False
    )
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.door == "channel:telegram"
    assert await lua_redis.get(settings.keyspace.route_door_kind_key("chat")) == "channel"


async def test_a_route_holding_threads_is_still_editable_on_every_other_field(manager, lua_redis):
    settings = ConversationsSettings()
    await manager.put_route(_api_route())
    await lua_redis.zadd(settings.keyspace.route_threads_key("chat"), {"bridge:chat:alice/user-1": 1.0})

    assert await manager.put_route(_api_route(target_name="other")) is False
    stored = await manager.get_route("chat")
    assert stored is not None
    assert stored.target_name == "other"


async def test_list_reads_the_index_and_the_rows_in_lockstep(manager, lua_redis):
    await manager.put_route(_api_route("a"))
    await manager.put_route(_api_route("b"))

    listed, unreadable = await manager.list_routes()
    assert set(listed) == {"a", "b"}
    assert unreadable == 0
    assert await lua_redis.smembers(_NAMES_KEY) == {"a", "b"}
