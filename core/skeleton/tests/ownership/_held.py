"""A point inside an ownership act held open: the first call of a wrapped step waits until it is let go."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any


class Held:
    """The first call of a wrapped function held until :meth:`release`; every later call goes straight through."""

    def __init__(self, wrapped: Callable[..., Awaitable[Any]]) -> None:
        self._wrapped = wrapped
        self.reached = asyncio.Event()
        self._go = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if not self.reached.is_set():
            self.reached.set()
            await self._go.wait()
        return await self._wrapped(*args, **kwargs)

    def release(self) -> None:
        self._go.set()


__all__ = ["Held"]
