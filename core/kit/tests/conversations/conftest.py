"""Redis fixtures for the conversation stores' tests: ``fakeredis`` (with Lua, str and bytes replies)
and an ``integration`` leg on the live Redis ``TAI42_KIT_REAL_REDIS_URL`` names."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import pytest
import redis.asyncio as aredis

from tai42_kit.clients.impl.redis import RedisConnect

from ..env_gated_tiers import require_real_redis  # noqa: TID252 shared across the suite's packages


@pytest.fixture(params=["fake", "fake-bytes", pytest.param("real", marks=pytest.mark.integration)])
async def redis(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    if request.param == "real":
        client = aredis.from_url(require_real_redis("the conversation stores on a real Redis"), decode_responses=True)
    else:
        client = fakeredis.FakeAsyncRedis(decode_responses=request.param == "fake")
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def key(redis: Any) -> AsyncIterator[str]:
    name = f"test:conversations:{uuid.uuid4().hex}"
    yield name
    await redis.delete(name)


@pytest.fixture
def connect(redis: Any) -> RedisConnect:
    @asynccontextmanager
    async def _connect() -> AsyncIterator[Any]:
        yield redis

    return _connect
