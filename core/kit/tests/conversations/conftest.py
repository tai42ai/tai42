"""Redis fixtures for the conversation stores' tests: ``fakeredis`` (with Lua, str and bytes replies)
and an opt-in ``integration`` leg on a real Redis, run when ``TAI42_KIT_REAL_REDIS_URL`` names one."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import fakeredis
import pytest
import redis.asyncio as aredis

from tai42_kit.clients.impl.redis import RedisConnect

REAL_REDIS_ENV = "TAI42_KIT_REAL_REDIS_URL"


@pytest.fixture(params=["fake", "fake-bytes", pytest.param("real", marks=pytest.mark.integration)])
async def redis(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    if request.param == "real":
        url = os.environ.get(REAL_REDIS_ENV)
        if not url:
            pytest.skip(f"real-Redis leg is opt-in: set {REAL_REDIS_ENV} to a Redis URL")
        client = aredis.from_url(url, decode_responses=True)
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
