"""The hold a worker keeps on a row of the ownership acts' two tables, the session record's lease shape.

A row is held by the worker whose token its ``holder`` names until its ``lease_until``; a row
whose ``holder`` is NULL or whose ``lease_until`` has passed is lapsed, and the next worker that
takes it completes it. Every write of a holding worker is fenced by its token.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from tai42_skeleton.sessions.lease_renewal import renew_every_third
from tai42_skeleton.sessions.settings import sessions_settings


def new_holder_token() -> str:
    """A fresh worker's token for the hold it takes."""
    return secrets.token_hex(16)


def lease_seconds() -> int:
    """The length of one hold's lease, a session holder's."""
    return sessions_settings().lease_seconds


async def run_renewing[T](renew: Callable[[], Awaitable[bool]], work: Coroutine[Any, Any, T]) -> T:
    """Run ``work`` while ``renew`` renews its hold as a session's holder renews its lease, and answer its result.

    A renewal that fails cancels ``work`` and is raised; one that finds the hold another's ends the
    renewal, and the work's fenced writes land nothing from then.
    """
    working = asyncio.ensure_future(work)
    renewal = asyncio.ensure_future(renew_every_third(renew))
    try:
        await asyncio.wait((working, renewal), return_when=asyncio.FIRST_COMPLETED)
        failure = renewal.exception() if renewal.done() else None
        if failure is not None and not working.done():
            raise failure
        return await working
    finally:
        for task in (working, renewal):
            task.cancel()
        await asyncio.gather(working, renewal, return_exceptions=True)


__all__ = ["lease_seconds", "new_holder_token", "run_renewing"]
