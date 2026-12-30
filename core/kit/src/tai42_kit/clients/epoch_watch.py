"""Who is told that the client epoch has advanced: the keepers of event loops that hold clients no running loop closes.

A retired epoch's clients close on the loop that made them. A loop kept between runs is run by nobody at the
advance, so its keeper is told and closes it.
"""

from __future__ import annotations

import logging
import threading
from typing import Protocol
from weakref import WeakSet

logger = logging.getLogger(__name__)


class EpochWatcher(Protocol):
    """A keeper of event loops, told of every advance of the client epoch."""

    def epoch_retired(self) -> None:
        """Take note that the client epoch has advanced.

        Runs on the thread that advanced it, where an event loop may be running: it must not wait.
        """
        ...


_watchers: WeakSet[EpochWatcher] = WeakSet()
_watchers_lock = threading.Lock()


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
