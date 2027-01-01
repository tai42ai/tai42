"""The commits this provider makes on its one branch, one at a time.

GitHub answers 409 to a commit made beside another on the same branch. The commits of one event
loop therefore take turns. A commit made elsewhere (another process, another loop, a person's push)
can still meet one of these, so a commit answered 409 is made again after a short random wait.
"""

from __future__ import annotations

import asyncio
import logging
import random
from asyncio import AbstractEventLoop
from collections.abc import Awaitable, Callable
from typing import Final
from weakref import WeakValueDictionary

import httpx

logger = logging.getLogger(__name__)

# The longest wait, in seconds, before each further try of a commit answered 409. The wait is
# random below it, so two processes that met once do not meet again in step.
CONFLICT_WAITS: Final = (0.25, 0.5, 1.0, 2.0, 2.0, 2.0, 2.0)

# A lock belongs to one event loop, and lives while a commit holds it or waits for it.
_turns: WeakValueDictionary[AbstractEventLoop, asyncio.Lock] = WeakValueDictionary()


async def commit_in_turn(commit: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
    """GitHub's answer to ``commit``, made while no other commit of this event loop is.

    ``commit`` reads what it replaces and sends the change, whole on every try, so a further try
    names the file as the other commit left it. The answer is a 409 only where every try met one;
    an exception of ``commit`` propagates at once.
    """
    turn = _turns.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with turn:
        for longest_wait in CONFLICT_WAITS:
            answer = await commit()
            if answer.status_code != httpx.codes.CONFLICT:
                return answer
            logger.info(
                "GitHub answered 409 to a commit on the storage branch; it is made again: %s", answer.text[:200]
            )
            await asyncio.sleep(random.uniform(0, longest_wait))  # noqa: S311 non-cryptographic randomness (jitter/backoff/id)
        return await commit()
