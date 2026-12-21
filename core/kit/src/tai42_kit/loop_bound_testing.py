"""The release, at a test's teardown, of the kit resources its event loop opened.

Each test runs on its own event loop and the kit keeps its pooled clients and registries per loop, so
what a test's loop opened outlives the test unless it is released there. A conftest decides which
tests take the fixture.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from tai42_kit.loop_bound import release_loop_bound_resources

__all__ = ["loop_resources_released"]


@pytest.fixture
async def loop_resources_released() -> AsyncIterator[None]:
    """Release the kit resources kept for the test's event loop at teardown."""
    yield
    await release_loop_bound_resources()
