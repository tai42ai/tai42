"""Every host-exec test runs on asyncio and on uvloop, and every host child it spawned is killed when it ends.

A host exec runs on whichever loop its caller runs: uvloop under uvicorn, asyncio elsewhere. The
two loops spawn and pipe a subprocess differently, so each test runs on both.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping

import pytest
from pytest_asyncio.plugin import LoopFactory

from ..._event_loops import LOOP_FACTORIES  # noqa: TID252 shared with the client tests
from .children import SPAWNED


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item) -> Mapping[str, LoopFactory]:
    return LOOP_FACTORIES


@pytest.fixture(autouse=True)
async def _kill_what_the_test_spawned() -> AsyncIterator[None]:
    yield
    while SPAWNED:
        await SPAWNED.pop().kill()
