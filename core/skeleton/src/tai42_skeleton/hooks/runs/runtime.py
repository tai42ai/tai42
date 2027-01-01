"""The per-process hook-run runtime: the clock, the claimer id, the stopping flag and the concurrency bound.

Every config apply drops and rebuilds the hooks manager, while an attempt begun before the apply
keeps running. So what must hold for ALL of this process's attempts lives here, as module state,
never on a manager: the stopping flag holds whichever manager generation accepts an event, and
``HOOKS_MAX_WORKERS`` bounds every attempt with one count. Nothing here is reset by a settings
reset.

The manager is only the store. Every step reads :func:`manager` at that moment, and every write on
a claimed job is fenced on the claimer id the job carries, which an apply does not change.
"""

from __future__ import annotations

import asyncio
import collections
import os
import secrets
import socket
import time
from typing import TYPE_CHECKING

from tai42_skeleton.hooks.manager_reach import hooks_manager

if TYPE_CHECKING:
    from tai42_skeleton.hooks.managers.base_hooks_manager import BaseHooksManager

# This process's claimer id, written as ``claimed_by`` on every job it claims.
_CLAIMED_BY = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"

# Set by the shutdown stop: an accept then writes its jobs unclaimed and spawns no attempt.
_STOPPING = False

# The attempts holding a slot of the per-process bound, and the waiters for one, oldest first.
_SLOTS_IN_USE = 0
_WAITERS: collections.deque[asyncio.Future[None]] = collections.deque()


def now() -> float:
    """The wall-clock time every hook-run timestamp, lease and due score is taken in."""
    return time.time()


def manager() -> BaseHooksManager:
    """The current hooks manager, read at this moment so a settings reset is followed."""
    return hooks_manager()


def claimed_by() -> str:
    """This process's claimer id."""
    return _CLAIMED_BY


def stopping() -> bool:
    """Whether the shutdown stop has begun in this process."""
    return _STOPPING


def spawns_attempts_now() -> bool:
    """Whether an accept or an operator's retry spawns its attempts at once.

    It does on the serving loop with the shutdown stop not begun; otherwise its runs are written unclaimed and due
    now, for any process's sweep.
    """
    from tai42_skeleton.app.instance import on_serving_loop

    return on_serving_loop() and not _STOPPING


def set_stopping(value: bool) -> None:
    """Set or clear the stopping flag (the sweep's start clears it, its stop sets it)."""
    global _STOPPING
    _STOPPING = value


def _limit() -> int:
    return manager().settings.max_workers


async def acquire_slot() -> None:
    """Take a slot of the per-process bound, or wait in line while the count is at the limit.

    The limit is read from the current settings at each admission, so a raised limit admits a new
    attempt at once and the waiting ones at the next release. A cancelled waiter leaves the line
    and takes no slot.
    """
    global _SLOTS_IN_USE
    if _limit() > _SLOTS_IN_USE:
        _SLOTS_IN_USE += 1
        return
    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    _WAITERS.append(waiter)
    try:
        await waiter
    except asyncio.CancelledError:
        if waiter in _WAITERS:
            _WAITERS.remove(waiter)
        elif waiter.done() and not waiter.cancelled():
            # Woken (a slot was handed over) at the moment it was cancelled: give the slot back.
            release_slot()
        raise


def release_slot() -> None:
    """Give a slot back, then hand slots to the waiters, oldest first, while the current limit allows."""
    global _SLOTS_IN_USE
    _SLOTS_IN_USE -= 1
    wake_waiters()


def wake_waiters() -> None:
    """Hand free slots to the waiters, oldest first, while the count is below the current limit."""
    global _SLOTS_IN_USE
    while _WAITERS and _limit() > _SLOTS_IN_USE:
        waiter = _WAITERS.popleft()
        if waiter.done():
            continue
        _SLOTS_IN_USE += 1
        waiter.set_result(None)


__all__ = [
    "acquire_slot",
    "claimed_by",
    "manager",
    "now",
    "release_slot",
    "set_stopping",
    "spawns_attempts_now",
    "stopping",
    "wake_waiters",
]
