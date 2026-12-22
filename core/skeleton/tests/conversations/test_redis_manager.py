"""``RedisConversationsManager`` put / get / delete / list against the faked redis
string + set seam."""

from __future__ import annotations

from typing import Any

from tai42_contract.conversations import ConversationRoute, ConversationRouteBody

from tai42_skeleton.conversations.managers.redis_conversations_manager import RedisConversationsManager

from .conftest import FakeRedis, deployment_api_route, store_on_fake_redis


def _channel_route(name: str = "line", **over) -> ConversationRoute:
    fields: dict[str, Any] = {
        "route_name": name,
        "door": "channel:twilio",
        "target_kind": "agent",
        "target_name": "relay",
        "runs_as": "svc",
        "our_identity": "+15550001111",
        "runs_as_fingerprint": "fp-1",
    }
    fields.update(over)
    return ConversationRouteBody.model_validate({"owner": "deployment", **fields}).root


async def test_put_creates_then_replaces(monkeypatch):
    fake = FakeRedis()
    manager = store_on_fake_redis(monkeypatch, fake, RedisConversationsManager)

    assert await manager.put_route(deployment_api_route()) is True  # newly created
    assert await manager.put_route(deployment_api_route(target_kind="agent", target_name="other")) is False  # replace

    got = await manager.get_route("chat")
    assert got is not None
    assert got.target_name == "other"
    # The name index and the per-route key stay in lockstep.
    assert fake._sets["conversations:route_names"] == {"chat"}


async def test_get_returns_none_for_unknown(monkeypatch):
    manager = store_on_fake_redis(monkeypatch, FakeRedis(), RedisConversationsManager)
    assert await manager.get_route("nope") is None


async def test_get_carries_the_callback_secret_for_internal_consumers(monkeypatch):
    manager = store_on_fake_redis(monkeypatch, FakeRedis(), RedisConversationsManager)
    await manager.put_route(deployment_api_route(callback_secret="the-secret"))
    got = await manager.get_route("chat")
    assert got is not None
    assert got.callback_secret == "the-secret"


async def test_delete_removes_and_reports(monkeypatch):
    fake = FakeRedis()
    manager = store_on_fake_redis(monkeypatch, fake, RedisConversationsManager)
    await manager.put_route(deployment_api_route())

    assert await manager.delete_route("chat") is True
    assert await manager.get_route("chat") is None
    assert await manager.delete_route("chat") is False
    assert fake._sets["conversations:route_names"] == set()


async def test_list_routes_returns_every_row(monkeypatch):
    manager = store_on_fake_redis(monkeypatch, FakeRedis(), RedisConversationsManager)
    await manager.put_route(deployment_api_route("a"))
    await manager.put_route(_channel_route("b"))

    listed, unreadable = await manager.list_routes()
    assert set(listed) == {"a", "b"}
    assert listed["a"].door == "api:conversations-messages"
    assert listed["b"].door.startswith("channel:")
    assert unreadable == 0


async def test_list_routes_skips_an_indexed_but_missing_row(monkeypatch):
    fake = FakeRedis()
    manager = store_on_fake_redis(monkeypatch, fake, RedisConversationsManager)
    await manager.put_route(deployment_api_route("live"))
    await manager.put_route(deployment_api_route("orphan"))
    # Drop only the row key, leaving the name in the index behind.
    del fake._strings["conversations:route:orphan"]

    listed, unreadable = await manager.list_routes()
    assert set(listed) == {"live"}
    assert unreadable == 1


async def test_list_routes_skips_an_unparseable_row(monkeypatch):
    fake = FakeRedis()
    manager = store_on_fake_redis(monkeypatch, fake, RedisConversationsManager)
    await manager.put_route(deployment_api_route("live"))
    await manager.put_route(deployment_api_route("corrupt"))
    # Overwrite the row with bytes that are not a valid route payload.
    fake._strings["conversations:route:corrupt"] = "{not json"

    listed, unreadable = await manager.list_routes()
    assert set(listed) == {"live"}
    assert unreadable == 1


async def test_list_routes_empty_when_no_index(monkeypatch):
    manager = store_on_fake_redis(monkeypatch, FakeRedis(), RedisConversationsManager)
    assert await manager.list_routes() == ({}, 0)
