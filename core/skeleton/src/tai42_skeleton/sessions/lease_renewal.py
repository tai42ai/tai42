"""A holder's renewal of its lease: every third of the session lease, for as long as it holds."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from tai42_skeleton.sessions.settings import sessions_settings


async def renew_every_third(renew: Callable[[], Awaitable[bool]]) -> None:
    """Call ``renew`` every third of the session lease until it answers that the hold is no longer the holder's.

    A failure of ``renew`` is raised.
    """
    third = sessions_settings().lease_seconds / 3
    while True:
        await asyncio.sleep(third)
        if not await renew():
            return


__all__ = ["renew_every_third"]
