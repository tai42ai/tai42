"""The threads that wait for a task's result, apart from the event loop's default ones.

A wait holds its thread until the task ends or its timeout passes. On the default threads, waits
that hold them all would keep a send, a state read or a cancel standing until one of them ends.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

_THREADS = ThreadPoolExecutor(thread_name_prefix="celery-result-wait")


async def wait_off_loop[**P, T](wait: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run the blocking ``wait`` on one of the waiting threads, in the caller's context."""
    context = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(_THREADS, lambda: context.run(wait, *args, **kwargs))
