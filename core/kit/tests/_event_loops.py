"""The event loops a kit test that depends on the loop runs on: asyncio and, where it exists, uvloop."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable

import pytest

LOOP_FACTORIES: dict[str, Callable[[], asyncio.AbstractEventLoop]] = {"asyncio": asyncio.new_event_loop}
if sys.platform != "win32":
    import uvloop

    LOOP_FACTORIES["uvloop"] = uvloop.new_event_loop

# A signal handler never ends a test blocked in uvloop (the loop hands the handler's exception to its
# exception handler), so a test on uvloop takes the thread method.
uvloop_timeout = pytest.mark.timeout(method="thread")

on_every_loop = pytest.mark.parametrize(
    "loop_factory",
    [
        pytest.param(factory, id=name, marks=uvloop_timeout if name == "uvloop" else ())
        for name, factory in LOOP_FACTORIES.items()
    ],
)
