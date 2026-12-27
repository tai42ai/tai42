"""Failures-only login throttling, fail-closed on a Redis outage."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from typing import Self

import pytest
from tai42_kit.clients.testing import client_ctx_yielding

from tai42_accounts_postgres import rate_limit
from tai42_accounts_postgres.rate_limit import RateLimitedError, RateLimiter
from tai42_accounts_postgres.settings import AccountsSettings

from .conftest import FakeRedis


class PipelineFakeRedis(FakeRedis):
    """The shared fake with the transaction the limiter counts in, and ``EXPIRE``'s ``NX`` option."""

    applying = False

    def _guard(self) -> None:
        if not self.applying:
            self.on_send()

    def on_send(self) -> None:
        """One command, or one transaction, reaches the store."""
        super()._guard()

    async def expire(self, key: str, ttl: int, nx: bool = False) -> bool:
        if nx and key in self._ttls:
            self._guard()
            return False
        return await super().expire(key, ttl)

    def pipeline(self, transaction: bool = True) -> _FakeTransaction:
        assert transaction is True
        return _FakeTransaction(self)


class _FakeTransaction:
    """Commands queued and applied together at ``execute``: with the store down, none is."""

    def __init__(self, fake: PipelineFakeRedis) -> None:
        self._fake = fake
        self._queue: list[Callable[[], Awaitable[object]]] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._queue.clear()

    def incr(self, key: str) -> None:
        self._queue.append(lambda: self._fake.incr(key))

    def expire(self, key: str, ttl: int, nx: bool = False) -> None:
        self._queue.append(lambda: self._fake.expire(key, ttl, nx))

    def ttl(self, key: str) -> None:
        self._queue.append(lambda: self._fake.ttl(key))

    async def execute(self) -> list[object]:
        self._fake.on_send()
        self._fake.applying = True
        try:
            return [await command() for command in self._queue]
        finally:
            self._fake.applying = False


class _DroppingFakeRedis(PipelineFakeRedis):
    """Loses the connection after the first thing sent to it."""

    sent = 0

    def on_send(self) -> None:
        self.sent += 1
        if self.sent > 1:
            raise ConnectionError("connection lost")


def _limiter(monkeypatch, fake: FakeRedis) -> RateLimiter:
    monkeypatch.setattr(rate_limit, "client_ctx", client_ctx_yielding(fake))
    settings = AccountsSettings()
    return RateLimiter(settings.redis, settings)


async def test_account_failures_up_to_threshold_do_not_raise(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    # Default threshold is 5, a free allowance: the first FIVE failures pass; the
    # lock lands only on the sixth (the first attempt after the threshold crossed).
    for _ in range(5):
        await limiter.record_failure("a@b.c", "10.0.0.1")


async def test_account_failure_after_threshold_raises_with_retry_after(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    for _ in range(5):
        await limiter.record_failure("a@b.c", "10.0.0.1")
    with pytest.raises(RateLimitedError) as exc:
        # The sixth failure is the first to lock, with a 1 s (2**0) backoff.
        await limiter.record_failure("a@b.c", "10.0.0.1")
    assert exc.value.retry_after == 1


async def test_clear_resets_account_counter(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    for _ in range(4):
        await limiter.record_failure("a@b.c", "10.0.0.1")
    await limiter.clear("a@b.c")
    # After a clear the counter starts over — four more failures still pass.
    for _ in range(4):
        await limiter.record_failure("a@b.c", "10.0.0.2")


async def test_ip_dimension_trips_without_an_account(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    # 30 per window is the default; the 31st IP failure locks, even email-less.
    for _ in range(30):
        await limiter.record_failure(None, "10.0.0.9")
    with pytest.raises(RateLimitedError):
        await limiter.record_failure(None, "10.0.0.9")


async def test_a_connection_lost_during_the_count_leaves_no_counter_without_an_end(monkeypatch):
    fake = _DroppingFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    with contextlib.suppress(ConnectionError):
        await limiter.record_failure(None, "10.0.0.1")
    assert set(fake._values) == set(fake._ttls)
    assert fake._values


async def test_a_counter_left_without_an_end_gets_one_at_the_next_failure(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    settings = AccountsSettings()
    key = f"{settings.key_prefix}:acc:login:ip:10.0.0.1"
    await fake.set(key, "31")
    with pytest.raises(RateLimitedError) as exc:
        await limiter.record_failure(None, "10.0.0.1")
    assert exc.value.retry_after == settings.login_ip_window_seconds
    assert await fake.ttl(key) == settings.login_ip_window_seconds


async def test_a_later_failure_does_not_move_the_end_of_the_address_window(monkeypatch):
    fake = PipelineFakeRedis()
    limiter = _limiter(monkeypatch, fake)
    key = f"{AccountsSettings().key_prefix}:acc:login:ip:10.0.0.1"
    await limiter.record_failure(None, "10.0.0.1")
    fake._ttls[key] = 60
    await limiter.record_failure(None, "10.0.0.1")
    assert await fake.ttl(key) == 60


async def test_redis_down_propagates_fail_closed(monkeypatch):
    fake = PipelineFakeRedis(raise_on=RuntimeError("redis down"))
    limiter = _limiter(monkeypatch, fake)
    with pytest.raises(RuntimeError, match="redis down"):
        await limiter.record_failure("a@b.c", "10.0.0.1")
