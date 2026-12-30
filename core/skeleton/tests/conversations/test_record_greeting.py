"""The per-thread owed first-contact greeting (keyspace 9) TTL.

A greeting carrying a ``{pairing_code}`` is bounded by the code's live window, so it is never
delivered after its code has died. A greeting with NO code carries nothing that expires, so it
takes the owed-greeting horizon instead of being dropped at the (short) pair-code lifetime.
"""

from __future__ import annotations

import pytest

from tai42_skeleton.conversations.records import ConversationRecordStore
from tai42_skeleton.conversations.settings import ConversationsSettings

from .conftest import _channel_route, store_on_fake_redis
from .fake_record_redis import FakeRecordRedis

pytestmark = pytest.mark.usefixtures("redis_conversations_backend")


async def test_pair_code_greeting_is_bounded_by_the_code_lifetime(monkeypatch):
    fake = FakeRecordRedis()
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    settings = ConversationsSettings()
    key = settings.keyspace.owed_greeting_key("t1")

    await store.record_owed_greeting("t1", "Welcome, code {code}", carries_pair_code=True, route=_channel_route())

    # A greeting that carries a live code never outlives the window its code is live for.
    assert fake.ttl_ms[key] == settings.pair_code_ttl_seconds * 1000


async def test_no_code_greeting_outlives_the_pair_code_lifetime(monkeypatch):
    fake = FakeRecordRedis()
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    settings = ConversationsSettings()
    key = settings.keyspace.owed_greeting_key("t2")

    await store.record_owed_greeting("t2", "Welcome!", carries_pair_code=False, route=_channel_route())

    # A code-less greeting has nothing that expires, so it takes the owed-greeting horizon and is
    # not dropped at the (shorter) pair-code lifetime.
    assert fake.ttl_ms[key] == settings.owed_greeting_ttl_seconds * 1000
    assert settings.owed_greeting_ttl_seconds > settings.pair_code_ttl_seconds


@pytest.mark.parametrize(("carries_pair_code", "seconds"), [(True, 60), (False, 7200)])
async def test_a_greeting_waits_as_long_as_its_route_says(monkeypatch, carries_pair_code, seconds):
    fake = FakeRecordRedis()
    store = store_on_fake_redis(monkeypatch, fake, ConversationRecordStore)
    route = _channel_route(pair_code_ttl_seconds=60, owed_greeting_ttl_seconds=7200)

    await store.record_owed_greeting("t3", "Welcome!", carries_pair_code=carries_pair_code, route=route)

    assert fake.ttl_ms[ConversationsSettings().keyspace.owed_greeting_key("t3")] == seconds * 1000
