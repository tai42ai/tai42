"""The release, as a test ends, of the kit resources its event loop opened.

Each test runs on its own event loop and the kit keeps its pooled clients and registries per loop, so
what a test's loop opened outlives the test unless it is released there. A suite's fixture enters it
for the tests it picks.

Free of any test runner, so it ships in the wheel and any runner can call it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from tai42_kit.loop_bound import release_loop_bound_resources

__all__ = ["loop_bound_resources_released_at_exit"]


@asynccontextmanager
async def loop_bound_resources_released_at_exit() -> AsyncIterator[None]:
    """Release the kit resources kept for the running event loop when the block exits, however it exits."""
    try:
        yield
    finally:
        await release_loop_bound_resources()
