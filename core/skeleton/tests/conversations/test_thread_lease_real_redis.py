"""The thread lease's release announcement over a real Redis.

Needs a live Redis: set ``TAI42_SKELETON_REAL_REDIS_URL``. The conversations Redis is configured with a short
read timeout, so a waiter that waits longer than it proves the release listener's read does not
expire while the holder runs.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import anyio
import pytest
from redis.asyncio import Redis
from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until, park_until_first_done

from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.conversations.thread_lease import ThreadLeaseLostError, ThreadTurnLease

from .._env_gated_tiers import require_real_redis

pytestmark = pytest.mark.integration

_READ_TIMEOUT_SECONDS = 0.5


@pytest.fixture
def redis_url(monkeypatch: pytest.MonkeyPatch) -> str:
    url = require_real_redis("the release listener's read on a real connection")
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", url)
    monkeypatch.setenv("CONVERSATIONS_SOCKET_TIMEOUT", str(_READ_TIMEOUT_SECONDS))
    monkeypatch.setenv("CONVERSATIONS_PREFIX", f"lease-test-{uuid.uuid4().hex}")
    return url


async def test_a_waiter_outlasting_the_read_timeout_takes_the_lease_at_the_release(
    redis_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    settings = ConversationsSettings()
    holder, waiter = ThreadTurnLease(lambda: settings), ThreadTurnLease(lambda: settings)
    held, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def _hold() -> None:
        async with holder.held("thread-1"):
            held.set()
            await park_until(release)

    async def _take() -> None:
        waiting.set()
        async with waiter.held("thread-1"):
            pass

    holding = asyncio.create_task(_hold())
    await asyncio.wait_for(held.wait(), WAIT_TIMEOUT_S)
    taking = asyncio.create_task(_take())
    await asyncio.wait_for(waiting.wait(), WAIT_TIMEOUT_S)
    with caplog.at_level(logging.ERROR, logger="tai42_skeleton.utils.redis_lease"):
        await asyncio.sleep(_READ_TIMEOUT_SECONDS * 3)
        assert not taking.done()
        release.set()
        await holding
        # A waiter the release does not wake waits out the holder's lease, past this bound.
        await asyncio.wait_for(taking, WAIT_TIMEOUT_S)
    assert "lost its subscription" not in caplog.text


async def test_a_lapsed_lease_is_taken_when_it_expires(redis_url: str) -> None:
    settings = ConversationsSettings()
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await client.set(settings.keyspace.thread_lease_key("thread-2"), "crashed-holder", px=400)
        started = time.perf_counter()
        # Its wait lasts the lapsed lease's remaining 400 ms; a waiter that waited a full lease is cut here.
        async with asyncio.timeout(WAIT_TIMEOUT_S), ThreadTurnLease(lambda: settings).held("thread-2"):
            waited = time.perf_counter() - started
            assert await client.get(settings.keyspace.thread_lease_key("thread-2")) != "crashed-holder"
        assert waited > 0.3
    finally:
        await client.aclose()


async def test_a_lease_whose_holder_is_cancelled_by_its_scope_is_free_at_once(redis_url: str) -> None:
    settings = ConversationsSettings()
    # The scope cancels its task again at every wait, the release's own included.
    with anyio.CancelScope() as scope:
        async with ThreadTurnLease(lambda: settings).held("thread-3"):
            scope.cancel()
            await asyncio.Event().wait()
    # A lease still taken is waited for its full length, past this bound.
    async with asyncio.timeout(WAIT_TIMEOUT_S), ThreadTurnLease(lambda: settings).held("thread-3"):
        pass


async def test_a_holder_whose_lease_was_gone_at_its_end_is_told(redis_url: str) -> None:
    settings = ConversationsSettings()
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        with pytest.raises(ThreadLeaseLostError):
            async with ThreadTurnLease(lambda: settings).held("thread-4"):
                await client.delete(settings.keyspace.thread_lease_key("thread-4"))
    finally:
        await client.aclose()


class _CutConnection:
    """A door to the real Redis that a test cuts: a reply lost with its connection, or no answer at all."""

    def __init__(self, url: str) -> None:
        target = urlsplit(url)
        self._host, self._port = target.hostname or "localhost", target.port or 6379
        # The command whose reply is lost, once.
        self.lose_reply_to: bytes | None = None
        self.replies_lost = 0
        self.answers = asyncio.Event()
        self.answers.set()

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(self._host, self._port)
        lost = False

        async def _send() -> None:
            nonlocal lost
            while data := await reader.read(65536):
                await park_until(self.answers)
                if self.lose_reply_to is not None and self.lose_reply_to in data:
                    self.lose_reply_to, lost = None, True
                up_writer.write(data)
                await up_writer.drain()

        async def _answer() -> None:
            while data := await up_reader.read(65536):
                if lost:
                    self.replies_lost += 1
                    return
                writer.write(data)
                await writer.drain()

        ends = [asyncio.create_task(_send()), asyncio.create_task(_answer())]
        try:
            await park_until_first_done(ends)
        finally:
            for end in ends:
                end.cancel()
            await asyncio.gather(*ends, return_exceptions=True)
            writer.close()
            up_writer.close()


@asynccontextmanager
async def _cut_connection(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_CutConnection]:
    """The conversations Redis reached through a door the test cuts, for the settings read inside."""
    door = _CutConnection(redis_url)
    server = await asyncio.start_server(door, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", f"redis://127.0.0.1:{port}{urlsplit(redis_url).path}")
    try:
        yield door
    finally:
        door.answers.set()
        server.close()


async def test_a_take_whose_reply_is_lost_holds_the_lease_at_once(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONVERSATIONS_RETRY_ATTEMPTS", "2")
    async with _cut_connection(redis_url, monkeypatch) as door:
        settings = ConversationsSettings()
        door.lose_reply_to = b"redis_lease:acquire"
        # A holder that takes its own lease for another's waits it out, past this bound.
        async with asyncio.timeout(WAIT_TIMEOUT_S), ThreadTurnLease(lambda: settings).held("thread-7"):
            pass
        assert door.replies_lost == 1


async def test_a_release_whose_reply_is_lost_tells_its_holder_nothing(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONVERSATIONS_RETRY_ATTEMPTS", "2")
    async with _cut_connection(redis_url, monkeypatch) as door:
        settings = ConversationsSettings()
        async with ThreadTurnLease(lambda: settings).held("thread-5"):
            door.lose_reply_to = b"redis_lease:release"
        assert door.replies_lost == 1


async def test_a_holder_with_no_answer_stops_before_another_takes_its_lease(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_SECONDS", "4")
    monkeypatch.setenv("CONVERSATIONS_THREAD_LEASE_REFRESH_SECONDS", "3")
    monkeypatch.setenv("CONVERSATIONS_SOCKET_TIMEOUT", "10")
    direct = ConversationsSettings()
    stopped = taken = 0.0

    async def _take() -> None:
        nonlocal taken
        async with ThreadTurnLease(lambda: direct).held("thread-6"):
            taken = time.monotonic()

    async def _hold(door: _CutConnection, entered: asyncio.Event) -> None:
        nonlocal stopped
        settings = ConversationsSettings()
        async with ThreadTurnLease(lambda: settings).held("thread-6"):
            door.answers.clear()
            entered.set()
            try:
                await asyncio.sleep(WAIT_TIMEOUT_S)
            finally:
                stopped = time.monotonic()
                door.answers.set()

    async with _cut_connection(redis_url, monkeypatch) as door:
        entered = asyncio.Event()
        holding = asyncio.create_task(_hold(door, entered))
        await asyncio.wait_for(entered.wait(), WAIT_TIMEOUT_S)
        await asyncio.wait_for(_take(), WAIT_TIMEOUT_S)
        with pytest.raises(ThreadLeaseLostError):
            await asyncio.wait_for(holding, WAIT_TIMEOUT_S)
    # The two fall together, so each may be seen late; a holder that waits a whole refresh for its answer stops
    # that much less the rest of its lease after the other's take.
    waited_out = 2 * direct.thread_lease_refresh_seconds - direct.thread_lease_seconds
    assert stopped < taken + waited_out / 2
