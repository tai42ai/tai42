"""A person's stored locale: seeded from the channel at first contact, left untouched by a
later turn, and overridable (or clearable) through the operator write door."""

from __future__ import annotations

import pytest

from tai42_skeleton.conversations.persons import ConversationPersonStore, PairingTarget

from .conftest import person_address, store_on_fake_redis
from .fake_record_redis import FakeRecordRedis

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_conversations_backend")]

_TARGET = PairingTarget(target_kind="agent", target_name="assistant")


async def test_first_contact_seeds_locale_and_later_turn_keeps_it(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationPersonStore)
    person, created = await store.ensure_provisional(_TARGET, person_address("+15550002222"), locale="he")
    assert created is True
    assert person.locale == "he"
    # A later turn carrying a different channel hint must not clobber the stored locale.
    again, created_again = await store.ensure_provisional(_TARGET, person_address("+15550002222"), locale="en")
    assert created_again is False
    assert again.locale == "he"


async def test_set_locale_overrides_and_clears(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationPersonStore)
    person, _ = await store.ensure_provisional(_TARGET, person_address("+15550003333"), locale="he")
    updated = await store.set_locale(person.person_id, "en-US")
    assert updated is not None
    assert updated.locale == "en-US"
    cleared = await store.set_locale(person.person_id, None)
    assert cleared is not None
    assert cleared.locale is None


async def test_set_locale_missing_person_returns_none(monkeypatch):
    store = store_on_fake_redis(monkeypatch, FakeRecordRedis(), ConversationPersonStore)
    assert await store.set_locale("nope", "he") is None


@pytest.mark.parametrize(
    ("survivor", "absorbed", "kept"),
    [("he", None, "he"), (None, "fr", "fr"), ("he", "fr", "he"), (None, None, None)],
    ids=["the-survivor-s", "the-absorbed-one-s", "both", "neither"],
)
async def test_a_merge_keeps_the_survivor_s_locale_or_takes_the_absorbed_one_s(lua_env, survivor, absorbed, kept):
    store = lua_env.manager.persons
    older, _ = await store.ensure_provisional(_TARGET, person_address("+15550002222"), locale=survivor)
    newer, _ = await store.ensure_provisional(_TARGET, person_address("+15550003333"), locale=absorbed)

    merged = await store.merge(newer.person_id, older.person_id)
    assert (merged.person_id, merged.locale) == (older.person_id, kept)
    assert await store.get_by_id(older.person_id) == merged
