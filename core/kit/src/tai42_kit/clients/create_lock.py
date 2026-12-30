"""The lock a pooled client is created under, and what its waiters learn of a creation that fails."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class _Turn:
    """One caller's wait for a create lock, and the creation failure it waited through."""

    __slots__ = ("failure",)

    def __init__(self) -> None:
        self.failure: Exception | None = None


class CreateLock(asyncio.Lock):
    """The lock one client is created under; a creation that fails under it fails every caller then waiting for it."""

    def __init__(self) -> None:
        """Start unlocked, with nobody waiting."""
        super().__init__()
        self._waiting: list[_Turn] = []

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[_Turn]:
        """Hold the lock; the turn carries the failure of a creation that failed while this caller waited."""
        turn = _Turn()
        self._waiting.append(turn)
        try:
            await self.acquire()
        finally:
            self._waiting.remove(turn)
        try:
            yield turn
        finally:
            self.release()

    def fail_waiting(self, failure: Exception) -> None:
        """Hand ``failure`` to every caller waiting now; a later one waits for a creation of its own."""
        for turn in self._waiting:
            turn.failure = failure
