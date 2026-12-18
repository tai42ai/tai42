"""A token-fenced Redis lease: a mutex held across processes, heartbeat-refreshed while its body runs.

The lease is ``SET key token NX PX lease``; while the body runs a heartbeat re-expires it as long as the key
still holds this holder's token, and the release deletes it only under the same token, so a holder whose lease
lapsed never deletes the lease another holder adopted. A crashed holder is recovered by TTL expiry. A lease that
can no longer be proven (taken, expired, or unreachable for its full length) cancels the body, which surfaces as
the holder's own lost error.

A release is announced on a release channel. A holder that finds the lease taken waits on its event loop's
release listener and retries the moment the holder releases, or when the holder's lease would lapse (a crashed
holder).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from asyncio import AbstractEventLoop
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from tai42_contract.errors import UnavailableError
from tai42_kit.clients import RedisConnectionSettings, client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.utils.redis_typing import eval_script

logger = logging.getLogger(__name__)


# Refresh the lease under this holder's token: 1 still held, 0 lost (expired or taken).
# KEYS[1]=lease key; ARGV = token, lease_ms.
_REFRESH_LUA = """
-- redis_lease:refresh
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
  return 1
end
return 0
"""

# Take the lease when it is free: {1, 0} taken; {0, pttl} held by another token for pttl more
# milliseconds (-1 when the key carries no expiry). KEYS[1]=lease key; ARGV = token, lease_ms.
_ACQUIRE_LUA = """
-- redis_lease:acquire
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
  return {1, 0}
end
return {0, redis.call('PTTL', KEYS[1])}
"""

# Release the lease only while this holder's token still holds it, so a lapsed holder never
# deletes the adopter's lease, and announce the release to the waiters.
# KEYS[1]=lease key; ARGV = token, release channel, member.
_RELEASE_LUA = """
-- redis_lease:release
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  redis.call('PUBLISH', ARGV[2], ARGV[3])
  return 1
end
return 0
"""

# The listener's re-subscribe backoff after a lost subscription: seconds, doubling to the ceiling.
_RESUBSCRIBE_BACKOFF_INITIAL = 1.0
_RESUBSCRIBE_BACKOFF_MAX = 30.0


@dataclass(frozen=True)
class LeaseSettings:
    """Where a lease lives and how long it lasts, read at each use so a settings reload is adopted."""

    redis: RedisConnectionSettings
    lease_seconds: float
    """How long a lease lasts past its last refresh."""
    refresh_seconds: float
    """How often a held lease is refreshed; below :attr:`lease_seconds`."""
    released_channel: str
    """The channel a release is announced on, carrying the released member."""


class LeaseWaitExpiredError(UnavailableError):
    """A lease stayed taken past the holder's bound on its wait; a loud, retriable 503."""


async def _wait_for_release(woken: asyncio.Event, seconds: float) -> None:
    """Wait until ``woken`` is set (a release, or a listener re-subscribe) or ``seconds`` pass.

    The bound is the holder's remaining lease: at its end a crashed holder's lease has lapsed,
    and a live holder's refresh has extended it, so the waiter retries either way.
    """
    try:
        async with asyncio.timeout(seconds):
            await woken.wait()
    except TimeoutError:
        # The wait ran its course without a release: retry now.
        return


class _LeaseReleaseListener:
    """One event loop's subscriber to a release channel, subscribed while a holder waits on it.

    The first waiter starts the subscriber task and enters once the subscription is confirmed, so
    no release published after its own retry is missed; the last waiter to leave stops the task
    and closes the subscription. Every release wakes the waiters registered for its member.
    """

    def __init__(self, channel: str, redis: Callable[[], RedisConnectionSettings], label: str) -> None:
        self._channel = channel
        self._redis = redis
        self._label = label
        self._waiters: dict[str, set[asyncio.Event]] = {}
        self._task: asyncio.Task[None] | None = None
        self._subscribed: asyncio.Future[None] | None = None

    @asynccontextmanager
    async def waiting(self, member: str) -> AsyncIterator[asyncio.Event]:
        """Register a wake-up event for ``member`` and yield it once the listener is subscribed.

        A first subscription that fails raises here, to every waiter entering on it.
        """
        woken = asyncio.Event()
        self._waiters.setdefault(member, set()).add(woken)
        try:
            subscribed = self._subscribed
            if self._task is None or self._task.done() or subscribed is None:
                subscribed = self._subscribed = asyncio.get_running_loop().create_future()
                self._task = asyncio.create_task(self._run(subscribed), name=f"redis-lease-listener:{self._channel}")
            await asyncio.shield(subscribed)
            yield woken
        finally:
            await self._leave(member, woken)

    async def _leave(self, member: str, woken: asyncio.Event) -> None:
        events = self._waiters.get(member)
        if events is not None:
            events.discard(woken)
            if not events:
                del self._waiters[member]
        if self._waiters or self._task is None:
            return
        task, self._task, self._subscribed = self._task, None, None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # Only the listener's own cancellation ends here; a cancel delivered to this waiter
            # while it waits for the listener to close is re-raised.
            current = asyncio.current_task()
            if current is not None and current.cancelling() > 0:
                raise

    def _wake(self, member: str) -> None:
        for woken in self._waiters.get(member, ()):
            woken.set()

    def _wake_all(self) -> None:
        for events in self._waiters.values():
            for woken in events:
                woken.set()

    def _on_reconnect(self) -> None:
        logger.warning(
            "%s lease release listener reconnected; waking every waiter, as a release sent while it was "
            "disconnected is not heard",
            self._label,
        )
        self._wake_all()

    async def _run(self, subscribed: asyncio.Future[None]) -> None:
        backoff = _RESUBSCRIBE_BACKOFF_INITIAL

        def _on_subscribed() -> None:
            nonlocal backoff
            backoff = _RESUBSCRIBE_BACKOFF_INITIAL
            if not subscribed.done():
                subscribed.set_result(None)
                return
            # A re-subscribe: a release published while the subscription was down was not
            # heard, so every waiter retries now.
            self._wake_all()

        while True:
            try:
                await self._listen(_on_subscribed)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not subscribed.done():
                    subscribed.set_exception(exc)
                    return
                logger.error(
                    "%s lease release listener lost its subscription; re-subscribing", self._label, exc_info=True
                )
                self._wake_all()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _RESUBSCRIBE_BACKOFF_MAX)

    async def _listen(self, on_subscribed: Callable[[], None]) -> None:
        redis = self._redis()
        # A dedicated connection with no read timeout: the listener waits for a release for as
        # long as a holder waits, and a pooled connection would be pinned for that whole wait.
        listener_redis = redis.model_copy(update={"socket_timeout": None})
        async with client_ctx(RedisClient, listener_redis, fresh=True) as r:
            # A reconnect the connection retry hides (the read reconnects and re-subscribes
            # inside the call, raising nothing) wakes every waiter too: a release published
            # while the connection was down was not heard.
            pubsub = r.pubsub(on_reconnect=self._on_reconnect)
            try:
                await pubsub.subscribe(self._channel)
                # The confirmation read is bounded by the configured read timeout, so a Redis that
                # accepts the connection but never answers fails the subscribe loudly.
                confirmation = await pubsub.get_message(timeout=redis.socket_timeout)
                if confirmation is None or confirmation.get("type") != "subscribe":
                    raise ConnectionError(
                        f"{self._label}: no subscription confirmation for lease release channel "
                        f"{self._channel!r}: {confirmation!r}"
                    )
                on_subscribed()
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=None)
                    if message is not None:
                        self._wake(_text(message["data"]))
            finally:
                await pubsub.aclose()


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# Per event loop, Redis and channel: a listener's subscriber task and events belong to one loop.
_listeners: WeakKeyDictionary[AbstractEventLoop, dict[tuple[str | None, str], _LeaseReleaseListener]] = (
    WeakKeyDictionary()
)
_listeners_lock = threading.Lock()


def _release_listener(settings: Callable[[], LeaseSettings], label: str) -> _LeaseReleaseListener:
    """The running loop's listener on the current release channel, made on first use."""
    loop = asyncio.get_running_loop()
    current = settings()
    where = (current.redis.redis_url, current.released_channel)
    with _listeners_lock:
        per_loop = _listeners.setdefault(loop, {})
        listener = per_loop.get(where)
        if listener is None:
            listener = per_loop[where] = _LeaseReleaseListener(
                current.released_channel, lambda: settings().redis, label
            )
        return listener


class _LeaseSignal:
    """Carries the heartbeat's lost verdict back to the holder so a self-cancel is told apart from an external one."""

    __slots__ = ("lost",)

    def __init__(self) -> None:
        self.lost = False


class RedisLease:
    """Token-fenced Redis leases under one settings source.

    Holds no live state of its own: every read goes through ``settings``, a zero-argument source of the current
    :class:`LeaseSettings`, so a settings reload is adopted at the next read, mid-hold included.
    """

    def __init__(self, settings: Callable[[], LeaseSettings], *, label: str) -> None:
        """Bind to the settings source ``settings``; ``label`` names the lease's owner in every log line."""
        self._settings = settings
        self._label = label

    @asynccontextmanager
    async def held(
        self,
        key: str,
        member: str,
        *,
        lost: Callable[[], Exception],
        wait_seconds: float | None = None,
    ) -> AsyncIterator[None]:
        """Hold the lease ``key`` for the body's duration, heartbeat-refreshed while it runs.

        ``member`` is what the release announces, so the waiters on this lease wake. A lease taken by another
        holder is waited for, at most ``wait_seconds`` when given (then :class:`LeaseWaitExpiredError`). A lease
        lost mid-body cancels the body and surfaces as ``lost()``.
        """
        token = uuid4().hex
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("RedisLease.held must run inside a task to be heartbeat-refreshed")
        signal = _LeaseSignal()
        heartbeat: asyncio.Task[None] | None = None
        try:
            await self._acquire(key, token, member, wait_seconds)
            heartbeat = asyncio.create_task(self._heartbeat(key, token, owner, signal, monotonic()))
            try:
                yield
            except asyncio.CancelledError:
                if signal.lost:
                    # This holder's own cancel from a lost lease — translate it; the task is
                    # un-cancelled so the raised error propagates normally, while a cancel from
                    # anywhere else passes through untouched.
                    if hasattr(owner, "uncancel"):
                        owner.uncancel()
                    raise lost() from None
                raise
        finally:
            pending_owner_cancel = False
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    # Only the heartbeat's own cancellation is swallowed here; a cancel
                    # delivered to the owner in this window (a real shutdown) leaves
                    # ``cancelling() > 0`` and is re-raised after the lease is released, never
                    # absorbed by this cleanup.
                    if owner.cancelling() > 0:
                        pending_owner_cancel = True
            # Token-guarded and unconditional: a SET that won server-side but was cancelled
            # before the body was entered is released here, and a lease never held is a
            # no-op (the token never matches).
            await self._release(key, token, member)
            if pending_owner_cancel:
                raise asyncio.CancelledError

    async def _acquire(self, key: str, token: str, member: str, wait_seconds: float | None) -> None:
        """Take the lease; while another holder has it, wait for its release and retry.

        A free lease is taken in one round trip. A taken one is waited for on the loop's release
        listener: each retry clears the wake-up first, so a release landing between the retry and
        the wait still wakes it, and each wait lasts at most the holder's remaining lease (and the
        rest of ``wait_seconds`` when given).
        """
        held_ms = await self._try_acquire(key, token)
        if held_ms is None:
            return
        deadline = None if wait_seconds is None else monotonic() + wait_seconds
        async with _release_listener(self._settings, self._label).waiting(member) as woken:
            while True:
                woken.clear()
                held_ms = await self._try_acquire(key, token)
                if held_ms is None:
                    return
                seconds = held_ms / 1000
                if deadline is not None:
                    left = deadline - monotonic()
                    if left <= 0:
                        raise LeaseWaitExpiredError(
                            f"{self._label}: lease {key!r} stayed taken for {wait_seconds}s; retry once its holder "
                            f"is done"
                        )
                    seconds = min(seconds, left)
                await _wait_for_release(woken, seconds)

    async def _try_acquire(self, key: str, token: str) -> int | None:
        """Take the lease if free (``None``); else the milliseconds to wait for it at most.

        That is the holder's remaining lease, or one full lease when the key carries no expiry.
        """
        settings = self._settings()
        lease_ms = int(settings.lease_seconds * 1000)
        async with client_ctx(RedisClient, settings.redis) as r:
            taken, pttl = await eval_script(r, _ACQUIRE_LUA, 1, key, token, lease_ms)
        if int(taken) == 1:
            return None
        return lease_ms if int(pttl) == -1 else max(int(pttl), 0)

    async def _heartbeat(
        self, key: str, token: str, owner: asyncio.Task[object], signal: _LeaseSignal, last_success: float
    ) -> None:
        """Re-expire the lease every ``refresh_seconds`` until it is lost.

        A transient Redis error is logged and retried, but only while under ``last_success +
        lease_seconds``: once that monotonic deadline passes the lease may already have lapsed
        server-side and been adopted, so the hold can no longer be proven and the owner is
        cancelled exactly as a returned-0 does. A lost lease cancels the owner, whose context
        turns the self-cancel into its lost error.
        """
        while True:
            await asyncio.sleep(self._settings().refresh_seconds)
            try:
                held = await self._refresh(key, token)
            except Exception:
                lease_seconds = self._settings().lease_seconds
                if monotonic() - last_success >= lease_seconds:
                    logger.warning(
                        "%s lease %s unreachable for its full TTL (%ss since the last proven refresh); it may be "
                        "adopted — cancelling its holder",
                        self._label,
                        key,
                        lease_seconds,
                    )
                    signal.lost = True
                    owner.cancel()
                    return
                logger.error(
                    "%s lease %s: refreshing failed; retrying in %ss",
                    self._label,
                    key,
                    self._settings().refresh_seconds,
                    exc_info=True,
                )
                continue
            if held != 1:
                logger.warning(
                    "%s lease %s no longer holds this holder's token (refresh returned %d); cancelling its holder",
                    self._label,
                    key,
                    held,
                )
                signal.lost = True
                owner.cancel()
                return
            last_success = monotonic()

    async def _refresh(self, key: str, token: str) -> int:
        settings = self._settings()
        async with client_ctx(RedisClient, settings.redis) as r:
            return int(await eval_script(r, _REFRESH_LUA, 1, key, token, int(settings.lease_seconds * 1000)))

    async def _release(self, key: str, token: str, member: str) -> None:
        try:
            settings = self._settings()
            async with client_ctx(RedisClient, settings.redis) as r:
                await eval_script(r, _RELEASE_LUA, 1, key, token, settings.released_channel, member)
        except Exception:
            logger.error("%s lease %s: releasing failed; its TTL is the hard bound", self._label, key, exc_info=True)


__all__ = ["LeaseSettings", "LeaseWaitExpiredError", "RedisLease"]
