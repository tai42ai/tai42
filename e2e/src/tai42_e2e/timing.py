"""How long an act of a case takes, for a figure the run's report keeps beside another's."""

from __future__ import annotations

import time
from collections.abc import Awaitable


async def timed[T](act: Awaitable[T]) -> tuple[T, float]:
    """What ``act`` answers, and the milliseconds it took."""
    started = time.perf_counter()
    answer = await act
    return answer, (time.perf_counter() - started) * 1000


__all__ = ["timed"]
