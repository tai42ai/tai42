"""A tools facet over a fixed set of registered names whose runs answer a scripted result."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from tai42_kit.time_testing import park_until

from tai42_skeleton.tools.binding.errors import UnknownToolError


class RunnableTools:
    """Resolves only ``registered`` names, as the real ``tai42_app.tools`` does, and records each run.

    A run waits on ``gate`` when one is set, raises ``exc`` when one is set, and otherwise answers ``result``.
    """

    def __init__(self, registered: set[str]) -> None:
        self.result: object = None
        self.exc: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.calls: list[tuple] = []
        self.retries: list[object] = []
        self._registered = registered

    async def get_tools(self):
        return {name: SimpleNamespace(name=name, meta=None) for name in self._registered}

    async def has_tool(self, key):
        return key in self._registered

    def base_of(self, name: str) -> str:
        return name

    async def get_tool(self, key):
        if key not in self._registered:
            raise UnknownToolError(key)
        return SimpleNamespace(name=key, meta=None)

    async def run_tool(self, key, arguments, *, offload_sync=False, extras=None, raise_failed_result=False, retry=None):
        self.calls.append((key, arguments, offload_sync))
        self.retries.append(retry)
        if self.gate is not None:
            await park_until(self.gate)
        if self.exc is not None:
            raise self.exc
        return self.result
