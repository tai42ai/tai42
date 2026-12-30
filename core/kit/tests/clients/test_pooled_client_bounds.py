"""The bounds a pooled client class sets on its clients: how long one may take to connect, and how long one stays
pooled without a lease."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tai42_contract.errors import ClientConnectError

from tai42_kit.clients import client_ctx
from tai42_kit.clients.background_end import wait_for_background_ends
from tai42_kit.clients.base import _shutdown_all_clients
from tai42_kit.time_testing import park_until, poll_until

from ._counting_pooled_client import CountingPooledClient, FakeConnection


def _hanging_class(seconds: float) -> type[CountingPooledClient]:
    class _Hanging(CountingPooledClient):
        def _connect_seconds(self, **kwargs: Any) -> float | None:
            return seconds

        async def _create(self, **kwargs: Any) -> FakeConnection:
            await super()._create(**kwargs)
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    return _Hanging


def _idling_class(seconds: float | None) -> type[CountingPooledClient]:
    class _Idling(CountingPooledClient):
        def _idle_seconds(self, client: FakeConnection) -> float | None:
            return seconds

    return _Idling


async def _lease(cls: type[CountingPooledClient], **kwargs: Any) -> None:
    async with cls().current(**kwargs):
        pass


@pytest.mark.parametrize("fresh", [False, True], ids=["pooled", "one-shot"])
async def test_a_connect_past_its_class_bound_fails_naming_the_bound(fresh: bool):
    with pytest.raises(ClientConnectError, match=r"did not complete within 0\.01s") as raised:
        async with client_ctx(_hanging_class(0.01), fresh=fresh, url="a"):
            pass
    assert isinstance(raised.value.__cause__, TimeoutError)


async def test_a_timeout_the_connect_itself_raises_is_not_the_bound_s():
    own = TimeoutError("the driver's own")

    class _Failing(CountingPooledClient):
        def _connect_seconds(self, **kwargs: Any) -> float | None:
            return 60

        async def _create(self, **kwargs: Any) -> FakeConnection:
            raise own

    with pytest.raises(TimeoutError) as raised:
        await _lease(_Failing, url="a")
    assert raised.value is own


async def test_every_caller_waiting_on_a_connect_that_hangs_fails_with_it():
    cls = _hanging_class(0.05)
    outcomes = await asyncio.gather(*(_lease(cls, url="a") for _ in range(10)), return_exceptions=True)
    assert [type(outcome) for outcome in outcomes] == [ClientConnectError] * 10
    assert cls.created == 1


async def test_a_caller_after_a_failed_connect_starts_one_of_its_own():
    cls = _hanging_class(0.01)
    for _ in range(2):
        with pytest.raises(ClientConnectError):
            await _lease(cls, url="a")
    assert cls.created == 2


async def test_a_waiter_of_a_cancelled_connect_starts_one_of_its_own():
    release = asyncio.Event()

    class _Slow(CountingPooledClient):
        async def _create(self, **kwargs: Any) -> FakeConnection:
            created = await super()._create(**kwargs)
            await park_until(release)
            return created

    first = asyncio.create_task(_lease(_Slow, url="a"))
    await poll_until(lambda: _Slow.created == 1)
    second = asyncio.create_task(_lease(_Slow, url="a"))
    await asyncio.sleep(0)
    first.cancel()
    await poll_until(lambda: _Slow.created == 2)
    release.set()
    await second
    await _shutdown_all_clients()


async def test_a_client_without_a_lease_for_its_idle_time_is_closed_and_the_next_lease_builds_another():
    cls = _idling_class(0.01)
    await _lease(cls, url="a")
    await poll_until(lambda: cls.closed == 1)
    await wait_for_background_ends()
    await _lease(cls, url="a")
    assert cls.created == 2
    await _shutdown_all_clients()


async def test_a_held_client_is_not_idle_and_its_idle_time_starts_at_its_last_release():
    cls = _idling_class(0.01)
    async with cls().current(url="a") as conn:
        await _lease(cls, url="a")
        await asyncio.sleep(0.05)
        assert not conn.closed
    await poll_until(lambda: conn.closed)


async def test_a_client_of_a_class_without_an_idle_time_stays_pooled():
    cls = _idling_class(None)
    await _lease(cls, url="a")
    await asyncio.sleep(0.02)
    assert cls.closed == 0
    await _shutdown_all_clients()


async def test_an_idle_client_the_shutdown_closed_is_closed_once():
    cls = _idling_class(0.01)
    await _lease(cls, url="a")
    await _shutdown_all_clients()
    await asyncio.sleep(0.03)
    assert cls.closed == 1
