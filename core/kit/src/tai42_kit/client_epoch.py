"""The process-wide client epoch: the generation the pooled clients and the cached settings are kept under.

One counter for both, never a second. A reload advances it; what was made under an earlier epoch is retired.
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol
from weakref import WeakSet

__all__ = [
    "EpochWatcher",
    "advance_client_epoch",
    "client_epoch_in_hold",
    "current_client_epoch",
    "held_client_epoch",
    "tell_epoch_watchers",
    "watch_client_epoch",
]

logger = logging.getLogger(__name__)

# Held for every read and write of the counter, and by whoever needs the epoch to stand still
# (:func:`held_client_epoch`): a reload's worker thread can advance it while the serving loop reads it.
_epoch_lock = threading.Lock()
_client_epoch = 0


class EpochWatcher(Protocol):
    """A keeper of event loops that hold clients no running loop closes, told of every advance of the client epoch.

    A retired epoch's clients close on the loop that made them. A loop kept between runs is run by nobody at the
    advance, so its keeper is told and closes it.
    """

    def epoch_retired(self) -> None:
        """Take note that the client epoch has advanced.

        Runs on the thread that advanced it, where an event loop may be running: it must not wait.
        """
        ...


_watchers: WeakSet[EpochWatcher] = WeakSet()
_watchers_lock = threading.Lock()


def advance_client_epoch() -> int:
    """Advance the process-wide client epoch and return the epoch just retired.

    New leases of a pooled client pool under the new epoch; the retired epoch's pools
    stay live until their last lease releases, or until their loop closes them:
    the idle ones (``close_retired_clients``), or all at a deadline (``drain_epoch``).
    The keepers of loops nobody runs now are told (:func:`watch_client_epoch`).
    The same counter stamps cached settings instances.
    """
    global _client_epoch
    with _epoch_lock:
        retired = _client_epoch
        _client_epoch += 1
    tell_epoch_watchers()
    return retired


def current_client_epoch() -> int:
    """The current client epoch — the value new leases and settings stamps carry."""
    with _epoch_lock:
        return _client_epoch


def held_client_epoch() -> threading.Lock:
    """What a ``with`` takes to hold the client epoch still for its block: an advance waits until the block ends.

    The blocks of every thread run one at a time. Inside one, the epoch is read with :func:`client_epoch_in_hold`
    alone, and nothing may await, advance the epoch or hold it again: the lock is not reentrant.

    It is the lock itself, never a context manager written in Python around it: an exception a signal raises in the
    enter or the exit of such a one leaves the lock held for as long as the exception's traceback lives.
    """
    return _epoch_lock


def client_epoch_in_hold() -> int:
    """The current client epoch, for a block that holds it (:func:`held_client_epoch`)."""
    return _client_epoch


def watch_client_epoch(watcher: EpochWatcher) -> None:
    """Tell ``watcher`` of every later advance of the client epoch, for as long as the watcher lives."""
    with _watchers_lock:
        _watchers.add(watcher)


def tell_epoch_watchers() -> None:
    """Tell every watcher that the epoch has advanced.

    A watcher's failure is logged, not raised: the epoch has advanced all the same, and every other watcher is told.
    """
    with _watchers_lock:
        watchers = list(_watchers)
    for watcher in watchers:
        try:
            watcher.epoch_retired()
        except Exception:
            logger.exception("%s failed to take note of a retired client epoch", type(watcher).__name__)
