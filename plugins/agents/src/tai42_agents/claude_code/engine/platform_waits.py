"""The waits on the platform's answer to a frame of the engine's, during which the clock of their turn stands."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Hashable
from typing import Protocol

from .protocol import ABSENT, Absent


class WaitOnPlatform(Protocol):
    """Stops the clock of a turn while ``wait`` goes on."""

    def __call__(self, wait: Hashable, *, turn: int) -> None:
        """Count nothing of ``turn``'s time until the platform answered ``wait``."""
        ...


class PlatformWaits:
    """Each wait of a question or a call on the platform's answer; one of background work stops no clock."""

    def __init__(self, *, wait_on_platform: WaitOnPlatform, platform_answered: Callable[[Hashable], None]) -> None:
        """Stop a turn's clock through ``wait_on_platform``, and let it go on through ``platform_answered``."""
        self._wait_on_platform = wait_on_platform
        self._platform_answered = platform_answered

    async def await_answer[T](self, answer: Awaitable[T], *, wait: Hashable, turn: int, work_id: str | Absent) -> T:
        """Await the answer to the frame ``wait`` names; the clock of ``turn`` stands meanwhile, a work's aside."""
        if work_id is not ABSENT:
            return await answer
        self._wait_on_platform(wait, turn=turn)
        try:
            return await answer
        finally:
            self._platform_answered(wait)
