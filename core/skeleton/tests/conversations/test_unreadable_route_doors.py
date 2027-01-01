"""The save and delete doors of a stored route the model does not read: its owner may write it anew and delete it.

The real durable manager and record store run on ``fakeredis[lua]`` under the ownership check, access control on.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError
from tai42_contract.ownership import RecordOutOfReachError

from tai42_skeleton.operations import conversations as ops

from .._fakes.caller_identity import bound_caller_identity
from .._fakes.conversation_operations import serve_operations_manager
from .._fakes.live_principals import every_owner_live
from .._fakes.ownership_check import set_ownership_gate
from .conftest import LuaEnv, _assert_park_cancelled, _seed_park, deployment_api_route

THREAD = "bridge:chat:alice/user-0"


@pytest.fixture
def store(wired: object, lua_env: LuaEnv, monkeypatch: pytest.MonkeyPatch) -> LuaEnv:
    """The ``wired`` door environment over the real manager, each route its owner's alone."""
    serve_operations_manager(monkeypatch, lambda: lua_env.manager)
    every_owner_live(monkeypatch)
    set_ownership_gate(monkeypatch, enable=True)
    return lua_env


async def _store_row(store: LuaEnv, **over: Any) -> None:
    """Alice's shared route ``chat``, its stored row rewritten with ``over`` past what the model reads."""
    route = deployment_api_route(owner="alice", visibility="shared", shared_with=["bob"])
    await store.manager.put_route(route)
    keyspace = store.manager.settings.keyspace
    row = {**route.model_dump(mode="json"), "reply_texts": {"error": "Something went wrong."}, **over}
    await store.redis.set(keyspace.route_key("chat"), json.dumps(row))
    await store.redis.set(keyspace.route_version_key, "rewritten")
    assert await store.manager.list_routes() == ({}, 1)


async def _save() -> dict[str, Any]:
    return await ops.create_conversation_route(
        route_name="chat",
        door="api:conversations-messages",
        target_kind="agent",
        target_name="relay",
        runs_as="svc",
        callback_url="https://example.com/cb",
    )


async def test_the_owner_saves_an_unreadable_route_anew_keeping_its_ownership(store: LuaEnv) -> None:
    await _store_row(store)

    with bound_caller_identity("alice"):
        saved = await _save()

    assert saved["created"] is False
    stored = await store.manager.get_route("chat")
    assert stored is not None
    assert (stored.owner, stored.visibility, stored.shared_with) == ("alice", "shared", ["bob"])
    assert stored.reply_texts is None
    assert stored.callback_secret == saved["callback_secret"] != "sec-1"
    assert (await store.manager.list_routes())[1] == 0


async def test_the_owner_deletes_an_unreadable_route_with_its_parks_and_thread_indexes(
    store: LuaEnv, interactions_parks: Any
) -> None:
    await _store_row(store)
    keyspace = store.manager.settings.keyspace
    await store.redis.zadd(keyspace.route_threads_key("chat"), {THREAD: 1})
    await store.redis.zadd(keyspace.thread_index_key("chat", THREAD), {"m-1": 1})
    parks, parks_redis = interactions_parks
    await _seed_park(parks, parks_redis, interaction_id="ia", group_id="ga", thread_id=THREAD)

    with bound_caller_identity("alice"):
        assert await ops.delete_conversation_route("chat") == {"removed": True, "route_name": "chat"}

    await _assert_park_cancelled(parks, parks_redis, interaction_id="ia", thread_id=THREAD)
    assert await store.redis.exists(keyspace.route_key("chat"), keyspace.route_door_kind_key("chat")) == 0
    assert await store.redis.exists(keyspace.route_threads_key("chat"), keyspace.thread_index_key("chat", THREAD)) == 0
    assert await store.manager.list_routes() == ({}, 0)


@pytest.mark.parametrize("caller", ["bob", "mallory", "root"])
async def test_nobody_but_the_owner_saves_or_deletes_an_unreadable_route(store: LuaEnv, caller: str) -> None:
    """A sharee, a stranger and an administrator are refused as on a readable route, the row left as it was."""
    await _store_row(store)
    row = await store.redis.get(store.manager.settings.keyspace.route_key("chat"))

    with bound_caller_identity(caller, is_admin=caller == "root"):
        with pytest.raises(RecordOutOfReachError):
            await _save()
        with pytest.raises(RecordOutOfReachError):
            await ops.delete_conversation_route("chat")

    assert await store.redis.get(store.manager.settings.keyspace.route_key("chat")) == row


async def test_a_route_whose_owner_cannot_be_told_is_refused_to_everybody(store: LuaEnv) -> None:
    await _store_row(store, owner=None)
    row = await store.redis.get(store.manager.settings.keyspace.route_key("chat"))

    for caller in ("alice", "root"):
        with bound_caller_identity(caller, is_admin=caller == "root"):
            with pytest.raises(ValidationError):
                await _save()
            with pytest.raises(ValidationError):
                await ops.delete_conversation_route("chat")

    assert await store.redis.get(store.manager.settings.keyspace.route_key("chat")) == row
