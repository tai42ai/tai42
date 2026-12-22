"""A point inside an ownership act held open: the first matching call of a wrapped step waits until it is let go."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from tai42_kit.time_testing import WAIT_TIMEOUT_S, park_until


class Held:
    """The first call of a wrapped function that ``when`` accepts held until :meth:`release`; every other call goes
    straight through. ``when`` accepts every call where none is given."""

    def __init__(self, wrapped: Callable[..., Awaitable[Any]], *, when: Callable[..., bool] | None = None) -> None:
        self._wrapped = wrapped
        self._when = when
        self.reached = asyncio.Event()
        self._go = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if not self.reached.is_set() and (self._when is None or self._when(*args, **kwargs)):
            self.reached.set()
            await park_until(self._go)
        return await self._wrapped(*args, **kwargs)

    def release(self) -> None:
        self._go.set()


async def lost_at(held: Held, act: Awaitable[Any]) -> None:
    """Run ``act`` up to ``held`` and cancel it there, as its worker is lost: what it wrote before stays."""
    task = asyncio.ensure_future(act)
    await asyncio.wait_for(held.reached.wait(), WAIT_TIMEOUT_S)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()


__all__ = ["Held", "lost_at"]
