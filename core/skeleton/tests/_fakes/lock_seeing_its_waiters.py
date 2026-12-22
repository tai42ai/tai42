"""A thread lock a test swaps in where code takes a ``threading.Lock``, to see which threads wait on it."""

from __future__ import annotations

import threading


class LockSeeingItsWaiters:
    """A ``threading.Lock`` that records in ``waiting`` the ids of the threads blocked taking it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.waiting: set[int] = set()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.waiting.add(threading.get_ident())
        try:
            return self._lock.acquire(blocking, timeout)
        finally:
            self.waiting.discard(threading.get_ident())

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_: object) -> None:
        self.release()
