"""The shared base for the Langfuse query objects: handle, off-loop client access, and the caps."""

from __future__ import annotations

import asyncio

import httpx

from tai42_monitoring_langfuse.client_manager import LangfuseClientManager

# The most rows one observations list call returns.
WALK_LIMIT = 1000


class _LangfuseQuery:
    """Holds the client manager every query surface shares."""

    def __init__(self, manager: LangfuseClientManager) -> None:
        self._m = manager

    async def _active_client(self) -> httpx.Client:
        # First use constructs the client — off the event loop.
        return await asyncio.to_thread(self._m.active_client)
