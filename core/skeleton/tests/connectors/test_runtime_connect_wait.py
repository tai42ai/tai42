"""The time one call has to connect, spent over every connect it makes."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import pytest
from tai42_contract.errors import ClientConnectError

from tai42_skeleton.connectors.runtime import connect_wait


@asynccontextmanager
async def _never_connects():
    await asyncio.Event().wait()
    yield


async def test_a_calls_second_connect_has_what_its_first_left(monkeypatch) -> None:
    monkeypatch.setattr(connect_wait, "mcp_client_settings", lambda: SimpleNamespace(connect_timeout_seconds=0.2))
    connects = connect_wait.ConnectWait()
    bounds: list[float | None] = []
    bounded = asyncio.timeout

    def _noted(seconds: float | None) -> asyncio.Timeout:
        bounds.append(seconds)
        return bounded(seconds)

    monkeypatch.setattr(asyncio, "timeout", _noted)

    @asynccontextmanager
    async def refused():
        await asyncio.sleep(0.15)
        raise ClientConnectError("refused")
        yield

    async with AsyncExitStack() as held:
        with pytest.raises(ClientConnectError, match="refused"):
            await connects.lease(held, refused())
        assert not connects.spent
        with pytest.raises(ClientConnectError, match=r"did not complete within 0\.2s"):
            await connects.lease(held, _never_connects())
    assert connects.spent
    first, second = bounds
    assert first is None
    assert second is not None
    assert 0 < second < 0.1


async def test_a_sessions_own_timeout_is_not_taken_for_the_connect_bound() -> None:
    @asynccontextmanager
    async def timed_out():
        raise TimeoutError("its own")
        yield

    async with AsyncExitStack() as held:
        with pytest.raises(TimeoutError, match="its own"):
            await connect_wait.ConnectWait().lease(held, timed_out())
