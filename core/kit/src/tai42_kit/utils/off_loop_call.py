"""The call of a function of either kind from async code, a plain one kept off the event loop."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any


async def call_off_loop(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Call ``func`` on the arguments and return its result, awaited where it is awaitable.

    A plain function runs on a worker thread, in a copy of the caller's context, so a blocking
    one does not hold the event loop; an awaitable it returns is awaited on the caller's loop.
    """
    if inspect.iscoroutinefunction(func):
        return await func(*args, **kwargs)
    result = await asyncio.to_thread(func, *args, **kwargs)
    return await result if inspect.isawaitable(result) else result
