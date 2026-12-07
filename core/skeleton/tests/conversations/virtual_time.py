"""A conversation test run in virtual time, so a wait the product makes is measured and not lived."""

from __future__ import annotations

import asyncio
import functools
import time
from collections.abc import Callable, Coroutine
from typing import Any

import pytest

from .._fakes.virtual_clock import run_on_virtual_clock


def in_virtual_time[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run the async ``test`` on the virtual clock loop, with ``time.time`` and ``time.monotonic`` on that clock too.

    Everything on the loop's timers and everything that reads ``time.time`` or ``time.monotonic``
    through the ``time`` module then shares one clock, which moves only by the waits made on it,
    whatever the host's speed. A clock imported by name (``from time import monotonic``) keeps the
    host's time.
    """

    @functools.wraps(test)
    def _run(*args: P.args, **kwargs: P.kwargs) -> None:
        async def _scenario() -> None:
            loop = asyncio.get_running_loop()
            started = time.time()
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(time, "time", lambda: started + loop.time())
                patch.setattr(time, "monotonic", loop.time)
                await test(*args, **kwargs)

        run_on_virtual_clock(_scenario)

    return _run


__all__ = ["in_virtual_time"]
