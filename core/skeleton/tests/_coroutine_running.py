"""Run a coroutine body from a synchronous test, and let the event loop turn."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any


def run_within(context: AbstractAsyncContextManager[Any], body: Callable[[], Awaitable[None]]) -> None:
    """Run ``body`` on a fresh event loop inside ``context``."""

    async def _run() -> None:
        async with context:
            await body()

    asyncio.run(_run())


async def turn_the_loop(turns: int = 20) -> None:
    """Let the event loop run ``turns`` turns, so the tasks already started run up to their next real wait."""
    for _ in range(turns):
        await asyncio.sleep(0)
