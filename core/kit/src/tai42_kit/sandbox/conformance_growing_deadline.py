"""A deadline case judged once its exec reached, before its deadline, the point of its command the case needs.

A deadline case judges what an exec's deadline does to an exec that got somewhere in its
command before it: started, gave its output, ended. How soon a host gets a command there is
the host's own, so the case learns from the exec itself whether it got there (a file the
command leaves, the output it gave) and judges only then; an exec that had not leaves the case
unjudged, and the case runs again at twice the deadline.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from tai42_contract.sandbox import SandboxSession

from tai42_kit.sandbox.conformance_harness import has_file, remove_files

logger = logging.getLogger(__name__)

# How many times an unjudged case runs again, each time at twice its deadline before.
_DEADLINE_DOUBLINGS = 4

# How often a case looks for a file its exec leaves.
_FILE_LOOK_INTERVAL_SECONDS = 0.05


class DeadlineCaseUnjudgedError(Exception):
    """A deadline case's exec had not reached, by its deadline, the point of its command the case judges."""


async def judge_at_growing_deadlines(
    case: Callable[[float], Awaitable[None]], first_deadline_seconds: float, what: str
) -> None:
    """Run ``case`` at ``first_deadline_seconds``, and at twice its deadline each time it is unjudged.

    ``case`` takes its deadline in seconds; it fails by raising :class:`AssertionError` and is
    unjudged by raising :class:`DeadlineCaseUnjudgedError`. A case still unjudged at its last
    deadline fails, ``what`` naming it.
    """
    deadline_seconds = first_deadline_seconds
    for doubling in range(_DEADLINE_DOUBLINGS + 1):
        try:
            await case(deadline_seconds)
        except DeadlineCaseUnjudgedError as unjudged:
            if doubling == _DEADLINE_DOUBLINGS:
                raise AssertionError(
                    f"{what} was never judged: at a {deadline_seconds}s deadline too, {unjudged}"
                ) from unjudged
            logger.warning("%s unjudged at a %ss deadline, run again at twice it: %s", what, deadline_seconds, unjudged)
            deadline_seconds *= 2
        else:
            return


async def has_file_by(session: SandboxSession, name: str, at: float) -> bool:
    """Whether the file ``name`` is found there by ``at``, a time of the running loop's clock, looking until then."""
    loop = asyncio.get_running_loop()
    while True:
        found = await has_file(session, name)
        if loop.time() > at:
            return False
        if found:
            return True
        await asyncio.sleep(_FILE_LOOK_INTERVAL_SECONDS)


async def remove_leftovers_and_read_clock(session: SandboxSession, *leftovers: str) -> float:
    """Remove the files ``leftovers`` an earlier run of a case's exec left; the running loop's time once they are gone.

    The case starts its exec after that time: the exec's deadline falls no earlier than that
    time plus its ``timeout_seconds``.
    """
    await remove_files(session, *leftovers)
    return asyncio.get_running_loop().time()


async def sleep_until(at: float) -> None:
    """Sleep until ``at``, a time of the running loop's clock."""
    await asyncio.sleep(max(0.0, at - asyncio.get_running_loop().time()))
