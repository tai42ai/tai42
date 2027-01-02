"""The fleet mutex: one holder at a time of a named lock, across every worker of the fleet.

On a bus with Redis the lock is a :class:`~tai42_skeleton.utils.redis_lease.RedisLease` under the bus's key
root (``{key_root}:bus:lock:{name}``), heartbeat-refreshed while its holder runs, so a hold may span a fleet
broadcast. On :meth:`~tai42_skeleton.app.bus.worker_bus.WorkerBus.local` — one process, the whole fleet — it is a
process-wide ``threading.Lock`` per name, taken off the event loop so holders on different event loops (one per
thread) exclude each other too. Either way a wait longer than ``TAI_BUS_LOCK_WAIT_SECONDS`` raises
:class:`~tai42_skeleton.utils.redis_lease.LeaseWaitExpiredError`, and a Redis lease lost mid-hold cancels the
holder's body and raises :class:`FleetLockLostError`.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from tai42_contract.errors import UnavailableError

from tai42_skeleton.utils.redis_lease import LeaseSettings, LeaseWaitExpiredError, RedisLease

if TYPE_CHECKING:
    from tai42_skeleton.app.bus_settings import BusSettings


class FleetLockLostError(UnavailableError):
    """A fleet lock was lost mid-hold (its lease lapsed or another worker took it); a loud, retriable 503."""


# The process-wide locks of the busless twin, by name; never removed, as names are a fixed few.
_process_locks: dict[str, threading.Lock] = {}
_process_locks_guard = threading.Lock()


def _process_lock(name: str) -> threading.Lock:
    with _process_locks_guard:
        lock = _process_locks.get(name)
        if lock is None:
            lock = _process_locks[name] = threading.Lock()
        return lock


@asynccontextmanager
async def process_exclusive(name: str, *, wait_seconds: float) -> AsyncIterator[None]:
    """Hold the process-wide lock ``name`` for the body's duration, from any event loop of the process.

    The lock is taken in a worker thread, so the loop keeps running while it waits. A waiter cancelled before
    the take completes releases the lock the moment its take lands, so a cancel never strands it.
    """
    lock = _process_lock(name)
    taking = asyncio.ensure_future(asyncio.to_thread(lock.acquire, timeout=wait_seconds))
    try:
        taken = await asyncio.shield(taking)
    except asyncio.CancelledError:
        taking.add_done_callback(_release_if_taken(lock))
        raise
    if not taken:
        raise LeaseWaitExpiredError(f"lock {name!r} stayed taken for {wait_seconds}s; retry once its holder is done")
    try:
        yield
    finally:
        lock.release()


def _release_if_taken(lock: threading.Lock) -> Callable[[asyncio.Future[bool]], None]:
    def _release(taking: asyncio.Future[bool]) -> None:
        if not taking.cancelled() and taking.exception() is None and taking.result():
            lock.release()

    return _release


class WorkerBusExclusiveMixin:
    """The fleet mutex surface of :class:`~tai42_skeleton.app.bus.worker_bus.WorkerBus`: :meth:`exclusive`."""

    if TYPE_CHECKING:
        # Supplied by the composed WorkerBus (set in WorkerBus.__init__).
        _settings: BusSettings
        _local: bool

    def _lease_settings(self) -> LeaseSettings:
        settings = self._settings
        return LeaseSettings(
            redis=settings.redis,
            lease_seconds=settings.lock_lease_seconds,
            refresh_seconds=settings.lock_refresh_seconds,
            released_channel=settings.lock_released_channel,
        )

    @asynccontextmanager
    async def exclusive(self, name: str) -> AsyncIterator[None]:
        """Hold the fleet lock ``name`` for the body's duration; one holder at a time across the fleet.

        A wait longer than :attr:`~tai42_skeleton.app.bus_settings.BusSettings.lock_wait_seconds` raises
        :class:`~tai42_skeleton.utils.redis_lease.LeaseWaitExpiredError`; a lease lost mid-hold cancels the body
        and raises :class:`FleetLockLostError`. Not re-entrant: a holder taking the same name again waits on
        itself until the wait bound.
        """
        settings = self._settings
        if self._local:
            async with process_exclusive(name, wait_seconds=settings.lock_wait_seconds):
                yield
            return

        def lost() -> FleetLockLostError:
            return FleetLockLostError(
                f"fleet lock {name!r} was lost mid-hold (expired or taken by another worker); retry the change"
            )

        lease = RedisLease(self._lease_settings, label=f"bus: fleet lock {name!r}")
        async with lease.held(settings.lock_key(name), name, lost=lost, wait_seconds=settings.lock_wait_seconds):
            yield


__all__ = ["FleetLockLostError", "WorkerBusExclusiveMixin", "process_exclusive"]
