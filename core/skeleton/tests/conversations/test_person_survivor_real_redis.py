"""The person an id stands for, its script run by a real Redis.

Needs a live Redis: set ``TAI42_SKELETON_REAL_REDIS_URL``.
"""

from __future__ import annotations

import uuid

import pytest
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from tai42_skeleton.conversations.persons import ConversationPersonStore, PairingTarget
from tai42_skeleton.conversations.settings import ConversationsSettings

from .._env_gated_tiers import require_real_redis
from .conftest import person_address

pytestmark = pytest.mark.integration

_WHY = "the person scripts on a real server"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> ConversationPersonStore:
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", require_real_redis(_WHY))
    monkeypatch.setenv("CONVERSATIONS_PREFIX", f"person-test-{uuid.uuid4().hex}")
    return ConversationPersonStore(ConversationsSettings())


async def test_every_id_of_a_chain_reads_as_its_survivor_until_the_survivor_s_erase_begins(
    store: ConversationPersonStore,
) -> None:
    target = PairingTarget(target_kind="agent", target_name="assistant")
    ids = [(await store.ensure_provisional(target, person_address(f"+1555{n}")))[0].person_id for n in range(3)]
    survivor = await store.merge((await store.merge(ids[2], ids[1])).person_id, ids[0])

    for person_id in ids:
        assert await store.get_by_id_or_survivor(person_id) == survivor
    assert await store.get_by_id_or_survivor("unknown") is None

    await store.mark_erasing(survivor.person_id)
    assert [await store.get_by_id_or_survivor(person_id) for person_id in ids] == [None, None, None]


async def test_a_pointer_at_a_survivor_with_no_row_fails_the_script(store: ConversationPersonStore) -> None:
    async with Redis.from_url(require_real_redis(_WHY)) as redis:
        await redis.set(store.settings.keyspace.person_absorbed_into_key("absorbed"), "gone")

    with pytest.raises(ResponseError, match="points at the survivor gone, whose row is gone"):
        await store.get_by_id_or_survivor("absorbed")


async def test_a_merge_gives_a_survivor_with_no_language_the_absorbed_person_s(store: ConversationPersonStore) -> None:
    target = PairingTarget(target_kind="agent", target_name="assistant")
    older, _ = await store.ensure_provisional(target, person_address("+15551"))
    newer, _ = await store.ensure_provisional(target, person_address("+15552"), locale="he")

    merged = await store.merge(newer.person_id, older.person_id)
    assert (merged.person_id, merged.locale) == (older.person_id, "he")
