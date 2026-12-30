"""The ownership completer's one-at-a-time lock, taken on the Redis its own settings name.

Needs a live Redis: set ``TAI42_SKELETON_REAL_REDIS_URL``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.bus_settings import skeleton_major
from tai42_skeleton.ownership import completer

from .._env_gated_tiers import require_real_redis

pytestmark = pytest.mark.integration


@pytest.fixture
def redis_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = require_real_redis("the completer's lock on a real Redis")
    monkeypatch.setenv("TAI_OWNERSHIP_COMPLETE_REDIS_URL", url)
    monkeypatch.setenv("TAI_DEFAULT_REDIS_URL", "redis://unreachable.invalid:6379")
    monkeypatch.setenv("TAI_SESSIONS_REDIS_URL", "redis://unreachable.invalid:6379")
    reset_all_settings()
    yield url
    reset_all_settings()


@pytest.fixture
async def client(redis_url: str) -> AsyncIterator[Redis]:
    async with Redis.from_url(redis_url) as redis:
        yield redis


def _run_as_installation(monkeypatch: pytest.MonkeyPatch, namespace: str) -> str:
    """Run what follows as a worker of the installation ``namespace``; returns the key of its lock."""
    monkeypatch.setenv("TAI_BUS_NAMESPACE", namespace)
    reset_all_settings()
    return f"{namespace}:v{skeleton_major()}:ownership:complete"


async def test_two_installations_on_one_redis_each_take_their_own_lock_in_one_interval(
    monkeypatch: pytest.MonkeyPatch, client: Redis
) -> None:
    one, other = f"one-{uuid4().hex}", f"other-{uuid4().hex}"
    keys = [_run_as_installation(monkeypatch, one)]
    try:
        assert await completer._complete_lock(30) is True  # pyright: ignore[reportPrivateUsage]

        keys.append(_run_as_installation(monkeypatch, other))
        assert await completer._complete_lock(30) is True  # pyright: ignore[reportPrivateUsage]
    finally:
        await client.delete(*keys)


async def test_one_worker_of_an_installation_takes_the_lock_for_an_interval_on_the_ownership_redis(
    monkeypatch: pytest.MonkeyPatch, client: Redis
) -> None:
    key = _run_as_installation(monkeypatch, f"one-{uuid4().hex}")
    try:
        assert await completer._complete_lock(30) is True  # pyright: ignore[reportPrivateUsage]
        assert await completer._complete_lock(30) is False  # pyright: ignore[reportPrivateUsage]

        assert 0 < await client.pttl(key) <= 30_000
    finally:
        await client.delete(key)
