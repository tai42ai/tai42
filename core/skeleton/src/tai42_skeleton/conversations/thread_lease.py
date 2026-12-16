"""The cross-worker per-thread turn mutex.

A turn forks a thread's agent checkpoint: it reads the parent memory, runs, and writes the
child back. Two workers running a turn on the SAME thread at once each fork the same parent
and the last write wins, dropping the other turn's memory. The per-worker FIFO in
:mod:`tai42_skeleton.conversations.caps` serializes only within one worker; this is the
mutex that serializes ACROSS workers.

It is a :class:`~tai42_skeleton.utils.redis_lease.RedisLease` in the conversations Redis, held
for the whole ``run_reserved`` span and heartbeat-refreshed while the turn runs; a crashed holder
is recovered by TTL expiry. A release is announced on the release channel
(:attr:`~tai42_skeleton.conversations.keyspace.ConversationsKeyspace.thread_lease_released_channel`)
with the thread id; a turn that finds the thread busy waits for it, without bound — the upstream
FIFO depth bounds how many ever queue here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from tai42_contract.errors import UnavailableError

from tai42_skeleton.conversations.settings import ConversationsSettings
from tai42_skeleton.utils.redis_lease import LeaseSettings, RedisLease


class ThreadLeaseLostError(UnavailableError):
    """The thread turn lease was lost mid-turn (its TTL lapsed or another worker adopted it).

    A loud, retriable 503 — the turn cannot trust its parent checkpoint any longer.
    """


class ThreadTurnLease:
    """The cross-worker per-thread turn mutex over the conversations Redis.

    Holds no live state of its own and keeps no settings instance: every read goes through
    ``settings`` — a zero-argument source of the current :class:`ConversationsSettings` — so a
    settings reload is adopted at the next read, mid-span included.
    """

    def __init__(self, settings: Callable[[], ConversationsSettings]) -> None:
        """Bind to the settings source ``settings``; every timing is read through it at its use."""
        self._settings = settings
        self._lease = RedisLease(self._lease_settings, label="conversations: thread")

    def _lease_settings(self) -> LeaseSettings:
        settings = self._settings()
        return LeaseSettings(
            redis=settings.redis,
            lease_seconds=settings.thread_lease_seconds,
            refresh_seconds=settings.thread_lease_refresh_seconds,
            released_channel=settings.keyspace.thread_lease_released_channel,
        )

    @asynccontextmanager
    async def held(self, thread_id: str) -> AsyncIterator[None]:
        """Hold ``thread_id``'s cross-worker lease for the body's duration, heartbeat-refreshed while it runs.

        A lease lost mid-body cancels the body and surfaces as :class:`ThreadLeaseLostError`.
        """
        if self._settings().in_memory:
            # No conversations Redis is no cross-process store, and a worker without one can
            # never run a turn — the mutex is an explicit local no-op, not a hidden skip.
            yield
            return
        key = self._settings().keyspace.thread_lease_key(thread_id)

        def lost() -> ThreadLeaseLostError:
            return ThreadLeaseLostError(
                f"conversation thread {thread_id!r} turn lease was lost mid-turn (expired or taken by "
                f"another worker); retry once the holder drains"
            )

        async with self._lease.held(key, thread_id, lost=lost):
            yield


__all__ = ["ThreadLeaseLostError", "ThreadTurnLease"]
