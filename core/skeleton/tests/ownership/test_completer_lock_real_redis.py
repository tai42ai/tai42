"""The ownership completer's one-at-a-time lock, taken on the Redis its own settings name.

Opt-in: set ``TAI42_SKELETON_REAL_REDIS_URL``.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.ownership import completer

pytestmark = pytest.mark.integration


@pytest.fixture
async def redis_url(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    url = os.environ.get("TAI42_SKELETON_REAL_REDIS_URL")
    if not url:
        pytest.skip("the completer's real-Redis lock test is opt-in: set TAI42_SKELETON_REAL_REDIS_URL")
    monkeypatch.setenv("TAI_OWNERSHIP_COMPLETE_REDIS_URL", url)
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://unreachable.invalid:6379")
    monkeypatch.setenv("TAI_SESSIONS_REDIS_URL", "redis://unreachable.invalid:6379")
    reset_all_settings()
    client = Redis.from_url(url)
    await client.delete("tai42:ownership:complete")
    yield url
    await client.delete("tai42:ownership:complete")
    await client.aclose()
    await release_loop_bound_resources()
    reset_all_settings()


async def test_one_worker_takes_the_lock_for_an_interval_on_the_ownership_redis(redis_url: str) -> None:
    assert await completer._complete_lock(30) is True  # pyright: ignore[reportPrivateUsage]
    assert await completer._complete_lock(30) is False  # pyright: ignore[reportPrivateUsage]

    client = Redis.from_url(redis_url)
    try:
        assert 0 < await client.pttl("tai42:ownership:complete") <= 30_000
    finally:
        await client.aclose()
