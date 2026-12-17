"""Every exec-attachment test runs on asyncio and on uvloop.

The attachment runs on whichever loop its caller runs: uvloop under uvicorn, asyncio elsewhere.
The two loops build their socket transports differently, so each test runs on both.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from pytest_asyncio.plugin import LoopFactory

from .._event_loops import LOOP_FACTORIES  # noqa: TID252 shared with the engine-response tests


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item) -> Mapping[str, LoopFactory]:
    return LOOP_FACTORIES
