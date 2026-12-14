"""How long the engine itself has run in one turn."""

from __future__ import annotations

import asyncio
from collections.abc import Hashable


class TurnClock:
    """Counts a turn's seconds, but for those it waits on the platform."""

    def __init__(self, seconds: float) -> None:
        """Start counting down from ``seconds``."""
        self._loop = asyncio.get_running_loop()
        self._left = seconds
        self._waits: set[Hashable] = set()
        self._ended = asyncio.Event()
        self._ran_out = False
        self._run()

    def stop_for(self, wait: Hashable) -> None:
        """Count nothing while ``wait`` goes on, beside any other."""
        if not self._waits:
            self._timer.cancel()
            self._left -= self._loop.time() - self._started_at
        self._waits.add(wait)

    def go_on_after(self, wait: Hashable) -> None:
        """End ``wait``, and count again where it was the last; a wait this clock does not know changes nothing."""
        if wait in self._waits:
            self._waits.remove(wait)
            if not self._waits and not self._ended.is_set():
                self._run()

    def close(self) -> None:
        """Count no more: the turn is over."""
        self._timer.cancel()
        self._ended.set()

    async def runs_out(self) -> bool:
        """Wait for the clock's end, and say whether the seconds ran out before it was closed."""
        await self._ended.wait()
        return self._ran_out

    def _run(self) -> None:
        self._started_at = self._loop.time()
        self._timer = self._loop.call_later(self._left, self._run_out)

    def _run_out(self) -> None:
        self._ran_out = True
        self._ended.set()
