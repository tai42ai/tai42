"""Connected clients' sessions as the session registry sends them the changed-list notices."""

from __future__ import annotations

import asyncio

from tai42_kit.time_testing import park_until

from tai42_skeleton.app.sessions import SessionRegistry


class StalledSession:
    """The session of a client that reads nothing until ``reads`` is set."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.reads = asyncio.Event()
        self.told = 0

    async def send_tool_list_changed(self) -> None:
        self.asked.set()
        await park_until(self.reads)
        self.told += 1


async def notices_sent(registry: SessionRegistry) -> None:
    """Return once every notice ``registry`` started has ended."""
    await asyncio.gather(*registry._sends)
