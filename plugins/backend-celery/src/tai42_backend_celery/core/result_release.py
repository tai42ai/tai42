"""The end of a Celery result object: released on the thread that made it, before its maker returns.

A result object reads, and unsubscribes as it is freed, over the result backend link of the thread
that made it, and it unsubscribes its task's channel whoever else reads it there. A traceback can
keep the object past its use, and the garbage collector then frees it on any thread at any moment:
a wait on the same task over that link would lose its answer.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


@contextmanager
def released(result: Any) -> Iterator[Any]:
    """Give ``result``; at the exit unsubscribe it here and let its backend go, so its freeing does nothing."""
    try:
        yield result
    finally:
        result.backend.remove_pending_result(result)
        result.backend = None
