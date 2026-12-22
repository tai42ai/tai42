"""The event loops a plugin test that depends on the loop runs on: asyncio and uvloop."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

import uvloop
from pytest_asyncio.plugin import LoopFactory

LOOP_FACTORIES: Mapping[str, LoopFactory] = {"asyncio": asyncio.new_event_loop, "uvloop": uvloop.new_event_loop}
