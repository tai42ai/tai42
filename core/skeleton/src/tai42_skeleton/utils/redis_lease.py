"""A token-fenced Redis lease: a mutex held across processes, heartbeat-refreshed while its body runs.

The lease is a key holding its holder's token, expiring after the lease; while the body runs a heartbeat
re-expires it as long as the key still holds this holder's token, and the release deletes it only under the same
token, so a holder whose lease lapsed never deletes the lease another holder adopted. The connection may send a
command again when its reply was lost, so the take and the refresh count a key holding their own token as theirs,
and a loss is never read from a release. A crashed holder is recovered by TTL expiry. A lease that
can no longer be proven (taken, expired, or unreachable for its full length) cancels the body, which surfaces as
the holder's own lost error, and so does a lease found gone at its release.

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
from tai42_kit.clients.impl.redis import KitAsyncPubSub, RedisClient, blocking_read_settings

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

# Take the lease when it is free or already under this holder's token: {1, 0} taken; {0, pttl} held by
# another token for pttl more milliseconds (-1 when the key carries no expiry).
# KEYS[1]=lease key; ARGV = token, lease_ms.
_ACQUIRE_LUA = """
-- redis_lease:acquire
local holder = redis.call('GET', KEYS[1])
if not holder or holder == ARGV[1] then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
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
    """A lease was not taken within the holder's bound on its wait; a loud, retriable 503."""


# The tasks nobody else holds until they end. The loop itself holds a task only weakly.
_ending: set[asyncio.Task[Any]] = set()


def _keep_until_done[T](task: asyncio.Task[T]) -> asyncio.Task[T]:
    _ending.add(task)
    task.add_done_callback(_ending.discard)
    return task


def _being_cancelled() -> bool:
    """Whether the running task was cancelled, also when closing a connection replaced the cancel by its own error."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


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
    no release published after its own retry is missed; the last waiter to leave stops the task,
    which closes the subscription without holding the waiter up. Every release wakes the waiters
    registered for its member.
    """

    def __init__(self, channel: str, settings: Callable[[], LeaseSettings], label: str) -> None:
        self._channel = channel
        self._settings = settings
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
            self._leave(member, woken)

    def _leave(self, member: str, woken: asyncio.Event) -> None:
        events = self._waiters.get(member)
        if events is not None:
            events.discard(woken)
            if not events:
                del self._waiters[member]
        if self._waiters or self._task is None:
            return
        _keep_until_done(self._task).cancel()
        self._task = self._subscribed = None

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
            except Exception as exc:
                if _being_cancelled():
                    logger.warning(
                        "%s lease release listener: closing its connection failed; it ends", self._label, exc_info=True
                    )
                    raise asyncio.CancelledError from exc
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
        settings = self._settings()
        async with client_ctx(RedisClient, blocking_read_settings(settings.redis), fresh=True) as r:
            # A reconnect the connection retry hides (the read reconnects and re-subscribes
            # inside the call, raising nothing) wakes every waiter too: a release published
            # while the connection was down was not heard.
            pubsub = r.pubsub(on_reconnect=self._on_reconnect)
            try:
                await self._subscribe(pubsub, settings)
                on_subscribed()
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=None)
                    if message is not None:
                        self._wake(_text(message["data"]))
            finally:
                await pubsub.aclose()

    async def _subscribe(self, pubsub: KitAsyncPubSub, settings: LeaseSettings) -> None:
        """Subscribe and read the confirmation, or raise.

        A Redis that accepts the connection but never answers fails the subscribe loudly: after the
        configured read timeout, and after one full lease at the latest.
        """
        try:
            async with asyncio.timeout(settings.lease_seconds):
                await pubsub.subscribe(self._channel)
                confirmation = await pubsub.get_message(timeout=settings.redis.socket_timeout)
        except TimeoutError as exc:
            raise ConnectionError(
                f"{self._label}: no subscription confirmation for lease release channel {self._channel!r}"
            ) from exc
        if confirmation is None or confirmation.get("type") != "subscribe":
            raise ConnectionError(
                f"{self._label}: no subscription confirmation for lease release channel "
                f"{self._channel!r}: {confirmation!r}"
            )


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
            listener = per_loop[where] = _LeaseReleaseListener(current.released_channel, settings, label)
        return listener


class _Hold:
    """One holder's hold of a lease: what names it, the task it cancels when lost, and the settings it works by."""

    __slots__ = (
        "_label",
        "_last",
        "_source",
        "cancels_before",
        "key",
        "lost",
        "member",
        "owner",
        "proven_until",
        "token",
    )

    def __init__(
        self, key: str, member: str, owner: asyncio.Task[Any], source: Callable[[], LeaseSettings], label: str
    ) -> None:
        self.key = key
        self.member = member
        self.owner = owner
        self.token = uuid4().hex
        # Set by the heartbeat as it cancels the owner, so its cancel is told apart from an external one.
        self.lost = False
        self.cancels_before = owner.cancelling()
        # The monotonic time the lease lasts to at least; set by the take and by every refresh.
        self.proven_until = 0.0
        self._source = source
        self._label = label
        self._last = source()

    def settings(self) -> LeaseSettings:
        """The current settings; while those are refused, the last ones that read, so the hold goes on."""
        try:
            self._last = self._source()
        except Exception:
            logger.error(
                "%s lease %s: its settings are refused; its hold goes on with the last good ones",
                self._label,
                self.key,
                exc_info=True,
            )
        return self._last

    def prove(self, sent: float, lease_seconds: float) -> None:
        """Note a lease of ``lease_seconds`` that Redis gave to a command sent at ``sent``, so no earlier than that."""
        self.proven_until = sent + lease_seconds

    def lose(self) -> None:
        self.lost = True
        self.owner.cancel()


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
        holder is waited for, at most ``wait_seconds`` when given (then :class:`LeaseWaitExpiredError`, also when
        Redis gives no answer). A lease lost mid-body cancels the body and surfaces as ``lost()``, and so does one
        found gone when the body ended.
        """
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("RedisLease.held must run inside a task to be heartbeat-refreshed")
        hold = _Hold(key, member, owner, self._settings, self._label)
        try:
            await self._acquire(hold, wait_seconds)
        except LeaseWaitExpiredError:
            # The try the limit cut may have taken the lease; the refusal does not wait for its release.
            self._start_release(hold)
            raise
        except BaseException:
            await asyncio.shield(self._start_release(hold))
            raise
        heartbeat = _keep_until_done(asyncio.create_task(self._heartbeat(hold)))
        try:
            yield
        except BaseException as exc:
            await self._end(hold, heartbeat, lost, exc)
            raise
        await self._end(hold, heartbeat, lost, None)

    async def _end(
        self,
        hold: _Hold,
        heartbeat: asyncio.Task[None],
        lost: Callable[[], Exception],
        failure: BaseException | None,
    ) -> None:
        """Release the lease and raise what the holder is told beside its body's own ``failure``.

        That is ``lost()`` for a lease lost mid-body or gone at the release, and a cancel of the owner that is not
        the heartbeat's. A cancel during the release does not cut it: it ends on its own.
        """
        heartbeat.cancel()
        gone = False
        cancel: asyncio.CancelledError | None = None
        try:
            gone = await asyncio.shield(self._start_release(hold))
        except asyncio.CancelledError as exc:
            cancel = exc
        if hold.lost:
            # The heartbeat's own cancel is taken back, so the error raised for it propagates normally.
            hold.owner.uncancel()
        body_cancelled = isinstance(failure, asyncio.CancelledError)
        if hold.owner.cancelling() > hold.cancels_before:
            if body_cancelled:
                return
            raise cancel or asyncio.CancelledError
        if hold.lost or gone:
            raise lost() from (None if body_cancelled else failure)

    async def _acquire(self, hold: _Hold, wait_seconds: float | None) -> None:
        """Take the lease within ``wait_seconds``, whatever part of the wait gets no answer; ``None`` sets no limit.

        With no time to wait a free lease is still taken: the one try lasts at most a full lease.
        """
        waits = wait_seconds is None or wait_seconds > 0
        cause: TimeoutError | None = None
        try:
            async with asyncio.timeout(wait_seconds if waits else hold.settings().lease_seconds) as limit:
                if waits:
                    await self._take(hold)
                    return
                if await self._try_acquire(hold) is None:
                    return
        except TimeoutError as exc:
            if not limit.expired():
                raise
            cause = exc
        raise LeaseWaitExpiredError(
            f"{self._label}: lease {hold.key!r} was not taken within {wait_seconds}s: another holder has it or "
            f"Redis gives no answer; retry later"
        ) from cause

    async def _take(self, hold: _Hold) -> None:
        """Take the lease; while another holder has it, wait for its release and retry.

        A free lease is taken in one round trip. A taken one is waited for on the loop's release
        listener: each retry clears the wake-up first, so a release landing between the retry and
        the wait still wakes it, and each wait lasts at most the holder's remaining lease.
        """
        if await self._try_acquire(hold) is None:
            return
        async with _release_listener(self._settings, self._label).waiting(hold.member) as woken:
            while True:
                woken.clear()
                held_ms = await self._try_acquire(hold)
                if held_ms is None:
                    return
                await _wait_for_release(woken, held_ms / 1000)

    async def _try_acquire(self, hold: _Hold) -> int | None:
        """Take the lease if free (``None``); else the milliseconds to wait for it at most.

        That is the holder's remaining lease, or one full lease when the key carries no expiry.
        """
        settings = self._settings()
        lease_ms = int(settings.lease_seconds * 1000)
        sent = monotonic()
        async with client_ctx(RedisClient, settings.redis) as r:
            taken, pttl = await eval_script(r, _ACQUIRE_LUA, 1, hold.key, hold.token, lease_ms)
        if int(taken) == 1:
            hold.prove(sent, settings.lease_seconds)
            return None
        return lease_ms if int(pttl) == -1 else max(int(pttl), 0)

    async def _heartbeat(self, hold: _Hold) -> None:
        """Re-expire the lease every ``refresh_seconds`` until it is lost.

        A failed or unanswered refresh is logged and retried, but only while the lease is proven: a
        full lease after the last command that took or refreshed it was sent, it may have lapsed
        server-side and been adopted, so the owner is cancelled then, exactly as a returned-0 does.
        No wait here, for the next refresh or for an answer, outlasts that moment. A lost lease
        cancels the owner, whose context turns the self-cancel into its lost error.
        """
        settings = hold.settings()
        while True:
            await asyncio.sleep(min(settings.refresh_seconds, hold.proven_until - monotonic()))
            settings = hold.settings()
            left = hold.proven_until - monotonic()
            if left <= 0:
                logger.warning(
                    "%s lease %s: no refresh was answered for its full length, so it may be adopted; cancelling its "
                    "holder",
                    self._label,
                    hold.key,
                )
                hold.lose()
                return
            sent = monotonic()
            try:
                async with asyncio.timeout(min(settings.refresh_seconds, left)):
                    held = await self._refresh(hold, settings)
            except Exception as exc:
                if _being_cancelled():
                    raise asyncio.CancelledError from exc
                logger.error(
                    "%s lease %s: refreshing failed; it is retried while the lease lasts",
                    self._label,
                    hold.key,
                    exc_info=True,
                )
                continue
            if held != 1:
                logger.warning(
                    "%s lease %s no longer holds this holder's token (refresh returned %d); cancelling its holder",
                    self._label,
                    hold.key,
                    held,
                )
                hold.lose()
                return
            hold.prove(sent, settings.lease_seconds)

    async def _refresh(self, hold: _Hold, settings: LeaseSettings) -> int:
        async with client_ctx(RedisClient, settings.redis) as r:
            return int(await eval_script(r, _REFRESH_LUA, 1, hold.key, hold.token, int(settings.lease_seconds * 1000)))

    def _start_release(self, hold: _Hold) -> asyncio.Task[bool]:
        return _keep_until_done(asyncio.create_task(self._release(hold)))

    async def _release(self, hold: _Hold) -> bool:
        """Free the lease if this hold's token still has it; whether it was gone already.

        Token-guarded, so a lease never taken, or adopted by another holder, is left as it is. A release that
        fails, or gets no answer for a full lease, is logged and tells nothing.

        Whether the lease was gone is read before the release: the connection may send a command again when its
        reply was lost, and a release sent twice finds the lease gone by its own first run.
        """
        settings = hold.settings()
        try:
            async with asyncio.timeout(settings.lease_seconds), client_ctx(RedisClient, settings.redis) as r:
                holder = await r.get(hold.key)
                await eval_script(r, _RELEASE_LUA, 1, hold.key, hold.token, settings.released_channel, hold.member)
        except Exception:
            logger.error(
                "%s lease %s: releasing failed; its TTL is the hard bound", self._label, hold.key, exc_info=True
            )
            return False
        return holder is None or _text(holder) != hold.token


__all__ = ["LeaseSettings", "LeaseWaitExpiredError", "RedisLease"]
