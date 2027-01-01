"""A thread's drive lease: one drive of a thread its caller named at a time, on any worker.

Every drive of such a thread, a call's first and a paused run's resume alike, holds the lease from before its first
read of the thread to its end; the delete of the thread's stored conversation holds it too, and so does a step's
takedown from its read of the thread to its write. The lease is the only thing a drive or a takedown waits for while
it holds a step of the pause index: a step's own lease is never waited for, so the two leases make no cycle. Two
calls whose tools each call a model on the other's thread do wait for each other, until the turn budget or the bound
ends a nested one, before it wrote anything.

A thread minted for one run is driven by that run alone and takes no lease.
"""

from __future__ import annotations

import asyncio
from asyncio import AbstractEventLoop
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from weakref import WeakKeyDictionary, WeakValueDictionary

from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.operations.model_call.errors import (
    ModelCallEndError,
    OwnCallsThreadDeleteError,
    OwnCallsThreadError,
    ThreadBusyError,
    ThreadDeleteLostError,
    ThreadDriveLostError,
    ThreadNeedsRedisError,
)
from tai42_skeleton.settings.model_call import model_call_redis_settings, model_call_settings
from tai42_skeleton.utils.redis_lease import LeaseSettings, LeaseWaitExpiredError, RedisLease

if TYPE_CHECKING:
    from tai42_skeleton.operations.model_call.thread_store import CallThread

#: What a busy thread's refusal says of it while a drive holds its lease.
RUNNING_STATE: Final = "a call is still running on it"

_KEY_PREFIX: Final = "model-call:thread-drive:"
_RELEASED_CHANNEL: Final = "model-call:thread-drive-released"


@dataclass(frozen=True)
class WaitBound:
    """How long one wait for a thread may last: the platform's redelivery horizon from the moment it began."""

    seconds: int
    deadline: float

    @classmethod
    def from_now(cls) -> WaitBound:
        """The bound of a wait that begins now."""
        seconds = interactions_settings().idle_ttl_seconds
        return cls(seconds=seconds, deadline=asyncio.get_running_loop().time() + seconds)

    @property
    def left(self) -> float:
        """The seconds left of the wait, none or less once it is over."""
        return self.deadline - asyncio.get_running_loop().time()

    def refusal(self, thread: CallThread, state: str) -> ThreadBusyError:
        """The ``409`` of a thread still busy at the bound, ``state`` what keeps it so."""
        return ThreadBusyError(thread.spoken_name, self.seconds, state)


_Lost = Callable[[], ModelCallEndError]
_Hold = Callable[["CallThread", WaitBound, _Lost], AbstractAsyncContextManager[None]]


def _lease_settings() -> LeaseSettings:
    settings = model_call_settings()
    return LeaseSettings(
        redis=model_call_redis_settings(),
        lease_seconds=settings.thread_lease_seconds,
        refresh_seconds=settings.thread_lease_refresh_seconds,
        released_channel=_RELEASED_CHANNEL,
    )


_redis_lease: Final = RedisLease(_lease_settings, label="model call: thread")


@asynccontextmanager
async def _held_in_redis(thread: CallThread, bound: WaitBound, lost: _Lost) -> AsyncIterator[None]:
    held = False
    try:
        async with _redis_lease.held(_KEY_PREFIX + thread.key, thread.key, lost=lost, wait_seconds=bound.left):
            held = True
            yield
    except LeaseWaitExpiredError as exc:
        if held:
            raise
        raise bound.refusal(thread, RUNNING_STATE) from exc


# A lock belongs to one event loop, and lives while a drive holds it or waits for it.
_locks: WeakKeyDictionary[AbstractEventLoop, WeakValueDictionary[str, asyncio.Lock]] = WeakKeyDictionary()


@asynccontextmanager
async def _held_in_process(thread: CallThread, bound: WaitBound, _lost: _Lost) -> AsyncIterator[None]:
    per_loop = _locks.setdefault(asyncio.get_running_loop(), WeakValueDictionary())
    lock = per_loop.get(thread.key)
    if lock is None:
        lock = per_loop[thread.key] = asyncio.Lock()
    try:
        async with asyncio.timeout(bound.left):
            await lock.acquire()
    except TimeoutError as exc:
        raise bound.refusal(thread, RUNNING_STATE) from exc
    try:
        yield
    finally:
        lock.release()


@dataclass(frozen=True)
class _Choice:
    """How the process holds a thread; ``None`` where it drives no thread a caller named."""

    hold: _Hold | None


_choice: _Choice | None = None


def choose_thread_drive_lease(*, redis_configured: bool, workers: int, execution_backend: bool) -> None:
    """Choose, once for the process, how it holds a thread.

    In the model call's Redis where it has one; else by a lock of the process where one process drives every thread,
    one ``tai serve`` worker and no execution backend; else not at all, and a call naming a thread is refused. A
    process that chose keeps its choice: a lock of the process and a lease in Redis do not see each other.
    """
    global _choice
    if _choice is not None:
        return
    if redis_configured:
        _choice = _Choice(_held_in_redis)
    elif workers == 1 and not execution_backend:
        _choice = _Choice(_held_in_process)
    else:
        _choice = _Choice(None)


def _chosen() -> _Choice:
    if _choice is None:
        raise RuntimeError("how a model call's thread is held is chosen as the process starts; it has not chosen yet")
    return _choice


# The keys of the threads the calls around this one hold.
_held_around: ContextVar[frozenset[str]] = ContextVar("tai42_model_call_threads_held", default=frozenset())


def _held_by_own_call(thread: CallThread) -> bool:
    """Whether a call this one runs inside holds ``thread``, a hold that ends only after this one.

    A run of its own started under that call, a background submit among them, starts in a fresh context: no hold is
    around it.
    """
    return thread.key in _held_around.get()


def refuse_own_calls_thread(thread: CallThread) -> None:
    """Refuse a call on the thread of a call it runs inside."""
    if _held_by_own_call(thread):
        raise OwnCallsThreadError(thread.spoken_name)


@asynccontextmanager
async def held_for_drive(thread: CallThread, bound: WaitBound) -> AsyncIterator[None]:
    """Hold ``thread`` for one drive of it; a drive that loses the hold is cancelled and ends with the ``503``."""
    if thread.minted:
        yield
        return
    hold = _chosen().hold
    if hold is None:
        raise ThreadNeedsRedisError(thread.spoken_name)
    async with hold(thread, bound, lambda: ThreadDriveLostError(thread.spoken_name)):
        token = _held_around.set(_held_around.get() | {thread.key})
        try:
            yield
        finally:
            _held_around.reset(token)


@asynccontextmanager
async def _held_beside_drives(thread: CallThread, lost: _Lost) -> AsyncIterator[None]:
    """Hold ``thread`` for a write that is no drive's; where the process holds no thread, no drive of one runs."""
    hold = _chosen().hold
    if hold is None:
        yield
        return
    async with hold(thread, WaitBound.from_now(), lost):
        yield


@asynccontextmanager
async def held_for_delete(thread: CallThread) -> AsyncIterator[None]:
    """Hold ``thread`` for the delete of its stored conversation, so no drive or takedown writes it back.

    A delete made from inside a call that holds the thread is refused.
    """
    if _held_by_own_call(thread):
        raise OwnCallsThreadDeleteError(thread.spoken_name)
    async with _held_beside_drives(thread, lambda: ThreadDeleteLostError(thread.spoken_name)):
        yield


@asynccontextmanager
async def held_for_takedown(thread: CallThread) -> AsyncIterator[None]:
    """Hold ``thread`` for a step's takedown, from its read of the thread to its write; a lost hold is the ``503``.

    A thread busy past the bound is the ``409``, the step left standing for the next call on the thread.
    """
    async with _held_beside_drives(thread, lambda: ThreadDriveLostError(thread.spoken_name)):
        yield


__all__ = [
    "RUNNING_STATE",
    "WaitBound",
    "choose_thread_drive_lease",
    "held_for_delete",
    "held_for_drive",
    "held_for_takedown",
    "refuse_own_calls_thread",
]
