"""The turn-engine cost bounds — three per-worker caps.

* a GLOBAL in-flight-turn ceiling of ``max_concurrent_turns``;
* a token bucket per ``bucket_key`` — an opaque key its door composes — refilling at
  ``per_address_turns_per_hour`` or the rate its door gives, whose over-limit verdict pays ONE slow-down reply per
  refill window and then drops silently. The buckets live in a cache bounded on both size
  and idle time;
* a per-thread FIFO of depth ``thread_queue_depth``, serialized in arrival order, refusing
  LOUDLY rather than growing an unbounded backlog.

The caps are a per-worker singleton. A settings reload is applied to that ONE instance, so
a turn in flight and one accepted after the reload always meet in the same FIFO and under
the same ceiling. The caps hold only that live state: every bound is read through a settings
source at its use, so the singleton never keeps a retired settings generation alive.

``run_reserved`` additionally holds the cross-worker per-thread mutex
(:class:`~tai42_skeleton.conversations.thread_lease.ThreadTurnLease`) for the turn's span, so
the FIFO's within-worker serialization extends across workers and two of them never fork one
thread's checkpoint.

``run_reserved`` acquires in two modes. A background turn waits UNBOUNDED for the whole
acquisition (``acquire_timeout_seconds=None``), behind an in-flight — possibly HITL-paused —
turn on this or a sibling worker. A live-caller sync door passes a bound over the ENTIRE
acquisition (local FIFO lock + cross-worker lease + global gate); a wait past it raises
:class:`ThreadBusyError` rather than blocking the caller past the proxy timeout. The bound is
disarmed before the turn body runs, so it never cuts a running turn short.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from enum import Enum, auto
from threading import RLock

from cachetools import LRUCache, TTLCache, cached
from tai42_contract.conversations import ConversationRoute, ThreadQueueOverflowError
from tai42_contract.errors import UnavailableError
from tai42_kit.settings import register_settings_reset

from tai42_skeleton.conversations.route_settings import route_settings
from tai42_skeleton.conversations.settings import ConversationsSettings, conversations_settings
from tai42_skeleton.conversations.thread_lease import ThreadTurnLease

logger = logging.getLogger(__name__)

# Seconds a per-address bucket is kept after its last message. A bucket refills fully in
# one hour at any configured rate, so one idle this long holds nothing a fresh one would not.
_BUCKET_IDLE_SECONDS = 3600.0


def _now() -> float:
    """Return the monotonic clock the caps read — one seam, so refill and cache expiry advance together."""
    return time.monotonic()


class ThreadBusyError(UnavailableError):
    """A live-caller sync door's bounded wait to acquire the per-thread turn slot elapsed.

    An in-flight — possibly HITL-paused on another worker — turn still held it: a loud,
    retriable 503 rather than blocking the caller past the proxy timeout. The background turn
    caller waits unbounded and never raises this.
    """


class AddressRateLimitedError(UnavailableError):
    """A bucket key is over its per-hour turn cap on a synchronous door.

    A loud, retriable refusal instead of the channel door's paid slow-down reply.
    """


class AddressAdmission(Enum):
    """The token bucket's verdict for one bucket key.

    Run the turn, run none but owe one slow-down reply (first over-limit hit of a window), or
    run none and send nothing.
    """

    ADMIT = auto()
    SHED_WITH_REPLY = auto()
    SHED_SILENT = auto()


class _TokenBucket:
    """One bucket key's token bucket plus its slow-down-reply cooldown.

    Capacity is one hour's worth of turns; it refills continuously at the per-hour rate.
    """

    __slots__ = ("capacity", "cooldown_until", "refill_per_second", "tokens", "updated")

    def __init__(self, per_hour: int, now: float) -> None:
        self.capacity = float(per_hour)
        self.tokens = float(per_hour)
        self.refill_per_second = per_hour / 3600.0
        self.updated = now
        # Next moment a slow-down reply may be paid; in the past, so the FIRST over-limit
        # hit is always the paid one.
        self.cooldown_until = 0.0

    def _refill(self, now: float) -> None:
        elapsed = now - self.updated
        if elapsed > 0:
            self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)
            self.updated = now

    def _rerate(self, per_hour: int) -> None:
        """Re-rate this bucket to ``per_hour`` IN PLACE.

        Never hand back tokens (they are only ever clamped down) and keep the refill clock,
        so no in-flight refill is corrupted. ``capacity`` doubles as the bucket's current rate.
        """
        self.capacity = float(per_hour)
        self.refill_per_second = per_hour / 3600.0
        self.tokens = min(self.tokens, float(per_hour))


class TurnSlot:
    """A turn's place under the global in-flight-turn ceiling, given back once: early, or as its turn ends."""

    __slots__ = ("_release",)

    def __init__(self, release: Callable[[], None] | None) -> None:
        """Hold the place ``release`` gives back; ``None`` holds none."""
        self._release = release

    def give_back(self) -> None:
        """Give the place back to the next waiting turn; a place already given back is left as it is."""
        release, self._release = self._release, None
        if release is not None:
            release()


class _ConcurrencyGate:
    """The global in-flight-turn ceiling, admitting waiters in arrival order.

    The limit is re-set in place rather than by rebuilding the gate, so a raised or lowered
    ceiling counts the turns already running against it instead of granting them a second one.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._in_flight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    def set_limit(self, limit: int) -> None:
        self._limit = limit
        self._admit_waiting()

    @asynccontextmanager
    async def held(self) -> AsyncIterator[TurnSlot]:
        await self._acquire()
        slot = TurnSlot(self._release)
        try:
            yield slot
        finally:
            slot.give_back()

    async def _acquire(self) -> None:
        if not self._waiters and self._in_flight < self._limit:
            self._in_flight += 1
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.done() and not waiter.cancelled():
                # Admitted and cancelled together: hand the slot straight back.
                self._release()
            else:
                with contextlib.suppress(ValueError):
                    self._waiters.remove(waiter)
            raise

    def _release(self) -> None:
        self._in_flight -= 1
        self._admit_waiting()

    def _admit_waiting(self) -> None:
        while self._waiters and self._in_flight < self._limit:
            waiter = self._waiters.popleft()
            if waiter.done():
                continue
            self._in_flight += 1
            waiter.set_result(None)


class TurnCaps:
    """The per-worker turn caps. One instance backs every turn on the worker.

    The instance holds only live state (the FIFO, its locks, the buckets, the in-flight
    ceiling). Every bound is read through ``settings`` — a zero-argument source of the current
    :class:`ConversationsSettings` — at its use, never kept, so no settings instance outlives
    the generation it belongs to.
    """

    def __init__(self, settings: Callable[[], ConversationsSettings]) -> None:
        """Build the caps' live state from the bounds ``settings`` currently returns."""
        self._settings = settings
        current = settings()
        self._gate = _ConcurrencyGate(current.max_concurrent_turns)
        self._lease = ThreadTurnLease(settings)
        self._thread_locks: dict[str, asyncio.Lock] = {}
        self._thread_waiters: dict[str, int] = {}
        # The global per-hour rate the live buckets were last re-rated to.
        self._applied_rate = current.per_address_turns_per_hour
        # Bounded on both axes: idle expiry drops a bucket indistinguishable from a fresh
        # one, and the size bound caps a flood of never-seen keys.
        self._buckets: TTLCache[str, _TokenBucket] = TTLCache(
            maxsize=current.address_bucket_max_entries, ttl=_BUCKET_IDLE_SECONDS, timer=_now
        )

    @property
    def settings(self) -> ConversationsSettings:
        """The current settings, read through the caps' settings source."""
        return self._settings()

    def reconfigure(self) -> None:
        """Apply the bounds the settings source now returns to the live state IN PLACE.

        The FIFO, its locks, the spent buckets and the in-flight ceiling are live state a
        running turn is held by, so they carry over; rebuilding them would run a second cohort
        of turns outside them.
        """
        current = self._settings()
        if current.address_bucket_max_entries != self._buckets.maxsize:
            resized: TTLCache[str, _TokenBucket] = TTLCache(
                maxsize=current.address_bucket_max_entries, ttl=_BUCKET_IDLE_SECONDS, timer=_now
            )
            resized.update(self._buckets)
            self._buckets = resized
        if current.per_address_turns_per_hour != self._applied_rate:
            # Re-rate the live buckets in place so a reload changes the limit an actively
            # sending key already sees; never hand back tokens (tokens are only ever clamped
            # down), and keep the refill clock so no in-flight refill is corrupted.
            new_rate = current.per_address_turns_per_hour
            for bucket in self._buckets.values():
                bucket._rerate(new_rate)
            self._applied_rate = new_rate
        self._gate.set_limit(current.max_concurrent_turns)

    def clamp_sync_wait(self, seconds: int, route: ConversationRoute) -> int:
        """``seconds`` bounded by ``route``'s ``sync_wait_max_seconds`` — the one clamp every door's sync wait takes."""
        return min(seconds, route_settings(route, self.settings).sync_wait_max_seconds)

    def effective_rate(self, override: int | None) -> int:
        """The per-hour turn rate a key runs at: a route's ``override``, else ``per_address_turns_per_hour``."""
        return override if override is not None else self.settings.per_address_turns_per_hour

    # -- the per-key token bucket --------------------------------------------

    def admit_address(self, bucket_key: str, per_hour: int | None = None) -> AddressAdmission:
        """Consume one token for ``bucket_key`` and answer whether its turn is admitted.

        If not, the verdict says whether this hit still owes a paid slow-down reply. The key
        is opaque here: each door composes one naming what its cap counts on.

        ``per_hour`` is the effective per-hour rate this key runs at: ``None`` uses the
        global ``per_address_turns_per_hour``, a value is the key's own rate. The
        rate is (re-)applied lazily on each call, so a bucket a settings reload re-rated to
        the global value has its RATE restored to its own on its next message — its
        clamped token BALANCE is not refunded (the never-refund invariant: tokens are only
        ever clamped down) — and one whose own rate changed adopts the new rate in place
        using the same clamp a reload does.
        """
        rate = self.effective_rate(per_hour)
        now = _now()
        bucket = self._buckets.get(bucket_key)
        if bucket is None:
            bucket = _TokenBucket(rate, now)
        elif bucket.capacity != float(rate):
            bucket._rerate(rate)
        bucket._refill(now)
        # Written back on EVERY hit, not just a miss: the write restarts the idle window,
        # so a key that keeps sending keeps its spent bucket.
        self._buckets[bucket_key] = bucket
        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return AddressAdmission.ADMIT
        if now >= bucket.cooldown_until:
            bucket.cooldown_until = now + (1.0 / bucket.refill_per_second)
            return AddressAdmission.SHED_WITH_REPLY
        return AddressAdmission.SHED_SILENT

    # -- per-thread FIFO + global semaphore ----------------------------------

    def reserve_thread_slot(self, thread_id: str) -> None:
        """Reserve a place in ``thread_id``'s FIFO, raising :class:`ThreadQueueOverflowError` at ``thread_queue_depth``.

        Synchronous, so an overflow is refused before any state is written for the message.
        Every reservation must be released by exactly one :meth:`run_reserved` or
        :meth:`release_thread_slot`.
        """
        waiting = self._thread_waiters.get(thread_id, 0)
        depth = self.settings.thread_queue_depth
        if waiting >= depth:
            raise ThreadQueueOverflowError(
                f"conversation thread {thread_id!r} already has {waiting} turns queued "
                f"(limit {depth}); retry once it drains"
            )
        self._thread_waiters[thread_id] = waiting + 1

    @asynccontextmanager
    async def run_reserved(
        self, thread_id: str, *, acquire_timeout_seconds: float | None = None
    ) -> AsyncIterator[TurnSlot]:
        """Run a turn holding ``thread_id``'s FIFO lock, its cross-worker lease and a global concurrency slot.

        Releases the reservation :meth:`reserve_thread_slot` took when the body exits. The body is given its
        :class:`TurnSlot`: a turn that gives it back early keeps the thread's order and lease to the body's end.

        ``acquire_timeout_seconds=None`` (the background turn caller) waits UNBOUNDED for the
        whole acquisition. A value bounds the ENTIRE acquisition — local FIFO lock, cross-worker
        lease and global gate — for a live-caller sync door: a wait past the bound raises
        :class:`ThreadBusyError` (503) instead of blocking the caller past the proxy timeout. The
        bound is disarmed before ``yield``, so it never fires once the turn body is running.
        """
        try:
            async with self._acquire_thread(thread_id, acquire_timeout_seconds, with_gate=True) as slot:
                yield slot
        finally:
            self.release_thread_slot(thread_id)

    @asynccontextmanager
    async def hold_thread(self, thread_id: str, *, acquire_timeout_seconds: float):
        """Hold ``thread_id``'s FIFO lock and cross-worker lease, with no global gate slot, while the body runs.

        Reserves its own place in the thread's FIFO (a full queue raises
        :class:`ThreadQueueOverflowError`) and gives it back on exit. For a caller that already holds
        a gate slot through :meth:`run_reserved` on another thread: a second slot taken while holding
        the first could wait on itself when the gate is full. The acquisition is bounded by
        ``acquire_timeout_seconds``; a wait past it raises :class:`ThreadBusyError` (503). The wait
        can last up to that bound behind a turn on the thread that holds its lock while it waits for a
        gate slot, and behind a ``delete-person`` call of the thread's person, which holds the lock
        only for its short already-gone steps or its 409.
        """
        self.reserve_thread_slot(thread_id)
        try:
            async with self._acquire_thread(thread_id, acquire_timeout_seconds, with_gate=False):
                yield
        finally:
            self.release_thread_slot(thread_id)

    @asynccontextmanager
    async def _acquire_thread(
        self, thread_id: str, acquire_timeout_seconds: float | None, *, with_gate: bool
    ) -> AsyncIterator[TurnSlot]:
        """Take ``thread_id``'s local FIFO lock, its cross-worker lease and, ``with_gate``, a global slot.

        Yields the turn's :class:`TurnSlot`; without the gate it holds no place, as one already given back.
        """
        lock = self._thread_locks.setdefault(thread_id, asyncio.Lock())
        async with AsyncExitStack() as stack:
            # Local lock FIRST preserves this worker's arrival order; the cross-worker lease
            # SECOND, so a turn waiting on a sibling worker holds no global gate slot while it
            # waits; the global ceiling LAST (its waits are short and the heartbeat covers the
            # lease across them). The bound wraps them ALL, then exits before the body: a
            # TimeoutError mid-acquire unwinds the stack (each entered context's own cancel-safe
            # release runs) and surfaces the loud 503.
            slot = TurnSlot(None)
            try:
                async with asyncio.timeout(acquire_timeout_seconds):
                    await stack.enter_async_context(lock)
                    await stack.enter_async_context(self._lease.held(thread_id))
                    if with_gate:
                        slot = await stack.enter_async_context(self._gate.held())
            except TimeoutError as exc:
                raise ThreadBusyError(
                    f"conversation thread {thread_id!r} is busy with an in-flight turn; the sync "
                    f"door's {acquire_timeout_seconds}s wait to acquire its turn slot elapsed; "
                    f"retry once it drains"
                ) from exc
            yield slot

    def release_thread_slot(self, thread_id: str) -> None:
        """Give back one reservation :meth:`reserve_thread_slot` took, so an aborted accept leaves the FIFO intact."""
        remaining = self._thread_waiters.get(thread_id, 0) - 1
        if remaining <= 0:
            # Thread drained: drop its lock and counter so the maps do not grow one entry
            # per distinct thread forever. A lock still held is never dropped.
            self._thread_waiters.pop(thread_id, None)
            lock = self._thread_locks.get(thread_id)
            if lock is not None and not lock.locked():
                self._thread_locks.pop(thread_id, None)
        else:
            self._thread_waiters[thread_id] = remaining


_CAPS_KEY = "conversations_turn_caps_singleton"
_CAPS_CACHE: LRUCache = LRUCache(maxsize=1)
_CAPS_LOCK = RLock()
_CAPS_STALE = False


@cached(_CAPS_CACHE, key=lambda *_args, **_kwargs: _CAPS_KEY, lock=_CAPS_LOCK)
def _build_turn_caps() -> TurnCaps:
    return TurnCaps(conversations_settings)


def get_turn_caps() -> TurnCaps:
    """The per-worker turn caps, built from ``CONVERSATIONS_*`` config and held for the process.

    New bounds from a settings reload are applied to the SAME instance.
    """
    global _CAPS_STALE
    with _CAPS_LOCK:
        caps = _build_turn_caps()
        if _CAPS_STALE:
            caps.reconfigure()
            _CAPS_STALE = False
        return caps


@register_settings_reset
def _reset_turn_caps() -> None:
    """Mark the caps' live state for reconfiguration on the next read.

    The instance is NOT dropped: a replacement would carry an empty FIFO and a second
    ceiling, so every turn in flight would lose its serialization the moment config reloads.
    """
    global _CAPS_STALE
    with _CAPS_LOCK:
        _CAPS_STALE = True


__all__ = [
    "AddressAdmission",
    "AddressRateLimitedError",
    "ThreadBusyError",
    "TurnCaps",
    "TurnSlot",
    "get_turn_caps",
]
