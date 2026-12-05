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

on_every_loop = pytest.mark.parametrize(
    "loop_factory",
    [pytest.param(factory, id=name) for name, factory in LOOP_FACTORIES.items()],
)
