"""A compute pool that runs each job in this process, on the caller's event loop."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class InProcessComputePool:
    """A stand-in for the compute pool whose ``run`` calls the job inline: no worker, no thread.

    A test on the virtual clock uses it so no wait leaves the loop, which the clock cannot jump over.
    """

    async def run(self, fn: Callable[..., Any], /, *args: Any, timeout: float | None = None) -> Any:
        return fn(*args)
