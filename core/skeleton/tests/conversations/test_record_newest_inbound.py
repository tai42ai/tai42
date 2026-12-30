"""A conversation's newest inbound medium id: the id the medium gave the newest message its participant sent.

It is written in the same step as an accepted message that carries a medium id, and on its own for a
message that arrives outside intake (a reply to a question, written before its answer is claimed);
it lives by the answer retention from its last write. The stores run the real script text on
``fakeredis[lua]``.
"""

from __future__ import annotations

import time

from tai42_skeleton.conversations.models import ConversationRecord
from tai42_skeleton.conversations.thread_ids import route_thread_id

from .conftest import RETENTION, LuaEnv, _channel_route, create_record

_CHANNEL = "chat-line"
_IDENTITY = "+15550001111"
_ADDRESS = "+15550002222"
_OTHER = "+15550003333"
_ROUTE = _channel_route(channel=_CHANNEL)


def _record(message_id: str, *, address: str = _ADDRESS, **update) -> ConversationRecord:
    now = time.time()
    fields = {
        "message_id": message_id,
        "route_name": "line",
        "door": _ROUTE.door,
        "thread_id": route_thread_id("line", address),
        "client_address": address,
        "our_identity": _IDENTITY,
        "origin": "client",
        "inbound_text": f"text of {message_id}",
        "answer_status": "answered",
        "answer": "noted",
        "created_at": now,
        "updated_at": now,
    }
    fields.update(update)
    return ConversationRecord(**fields)


async def _newest(lua_env: LuaEnv, address: str = _ADDRESS) -> str | None:
    return await lua_env.store.newest_inbound_message_id(_CHANNEL, _IDENTITY, address)


async def test_an_accepted_message_with_a_medium_id_becomes_the_conversations_newest_inbound(lua_env):
    await lua_env.manager.put_route(_ROUTE)
    await create_record(lua_env.store, _record("m-1", inbound_message_id="mid-1", provider_message_id="ev-1"))
    assert await _newest(lua_env) == "mid-1"

    await create_record(lua_env.store, _record("m-2", inbound_message_id="mid-2", provider_message_id="ev-2"))
    assert await _newest(lua_env) == "mid-2"


async def test_a_recorded_newest_inbound_is_read_back_for_its_conversation(lua_env):
    await lua_env.manager.put_route(_ROUTE)
    await create_record(lua_env.store, _record("m-1", inbound_message_id="mid-1"))

    await lua_env.store.record_newest_inbound(
        _CHANNEL, _IDENTITY, _ADDRESS, "mid-reply", retention_ttl_seconds=RETENTION
    )

    assert await _newest(lua_env) == "mid-reply"
    assert await _newest(lua_env, _OTHER) is None


async def test_a_recorded_newest_inbound_expires_with_the_answer_retention(lua_env):
    key = lua_env.store.settings.keyspace.newest_inbound_key(_CHANNEL, _IDENTITY, _ADDRESS)
    retention_ms = lua_env.store.settings.answer_retention_ttl_seconds * 1000
    await lua_env.store.record_newest_inbound(_CHANNEL, _IDENTITY, _ADDRESS, "mid-1", retention_ttl_seconds=RETENTION)
    assert retention_ms - 60_000 < await lua_env.redis.pttl(key) <= retention_ms

    await lua_env.redis.pexpire(key, 5000)
    await lua_env.store.record_newest_inbound(_CHANNEL, _IDENTITY, _ADDRESS, "mid-2", retention_ttl_seconds=RETENTION)
    assert retention_ms - 60_000 < await lua_env.redis.pttl(key) <= retention_ms
    assert await _newest(lua_env) == "mid-2"


async def test_an_accepted_message_without_a_medium_id_leaves_the_newest_inbound_as_it_was(lua_env):
    await lua_env.manager.put_route(_ROUTE)
    await create_record(lua_env.store, _record("m-1", inbound_message_id="mid-1"))
    await create_record(lua_env.store, _record("m-2"))

    assert await _newest(lua_env) == "mid-1"


async def test_an_accepted_messages_newest_inbound_expires_with_the_answer_retention(lua_env):
    await lua_env.manager.put_route(_ROUTE)
    await create_record(lua_env.store, _record("m-1", inbound_message_id="mid-1"))
    key = lua_env.store.settings.keyspace.newest_inbound_key(_CHANNEL, _IDENTITY, _ADDRESS)
    retention_ms = lua_env.store.settings.answer_retention_ttl_seconds * 1000
    assert retention_ms - 60_000 < await lua_env.redis.pttl(key) <= retention_ms


async def test_another_participants_message_moves_only_its_own_conversations_newest_inbound(lua_env):
    await lua_env.manager.put_route(_ROUTE)
    await create_record(lua_env.store, _record("m-1", inbound_message_id="mid-1"))
    await create_record(lua_env.store, _record("m-2", address=_OTHER, inbound_message_id="mid-other"))

    assert await _newest(lua_env) == "mid-1"
    assert await _newest(lua_env, _OTHER) == "mid-other"


async def test_a_conversation_with_no_message_has_no_newest_inbound(lua_env):
    assert await _newest(lua_env) is None
