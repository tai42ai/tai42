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

logger = logging.getLogger(__name__)

# How many times an unjudged case runs again, each time at twice its deadline before.
_DEADLINE_DOUBLINGS = 4

# How often a case looks for a file its exec leaves, and the ``timeout_seconds`` of each look.
_FILE_LOOK_INTERVAL_SECONDS = 0.05
_FILE_LOOK_TIMEOUT_SECONDS = 30.0

# The shell scripts of a look for the file named by their first argument, and of a read of it:
# the shell's own ``test``, never one a ``PATH`` may put first; a read of a file not there exits 3.
_FILE_LOOK_SCRIPT = 'test -e "$1"'
_FILE_READ_SCRIPT = 'test -e "$1" || exit 3; cat "$1"'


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


async def has_file(session: SandboxSession, name: str) -> bool:
    """Whether the file ``name``, in the session's working directory, is there, as a one-shot exec finds it."""
    result = await session.exec(["sh", "-c", _FILE_LOOK_SCRIPT, "sh", name], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code not in (0, 1):
        raise AssertionError(f"the look for {name} exited {result.exit_code}: {result.stderr.strip()}")
    return result.exit_code == 0


async def read_file(session: SandboxSession, name: str) -> str | None:
    """The text of the file ``name`` in the session's working directory, read by a one-shot exec; ``None`` if absent."""
    result = await session.exec(["sh", "-c", _FILE_READ_SCRIPT, "sh", name], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code == 3:
        return None
    if result.exit_code != 0:
        raise AssertionError(f"the read of {name} exited {result.exit_code}: {result.stderr.strip()}")
    return result.stdout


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


async def remove_files(session: SandboxSession, *names: str) -> None:
    """Remove the files ``names`` from the session's working directory, those not there included."""
    result = await session.exec(["rm", "-f", *names], timeout_seconds=_FILE_LOOK_TIMEOUT_SECONDS)
    if result.exit_code != 0:
        raise AssertionError(f"the files {names} could not be removed (exit {result.exit_code}): {result.stderr}")


async def start_case(session: SandboxSession, *leftovers: str) -> float:
    """Remove the files ``leftovers`` an earlier run of a case's exec left; the running loop's time once they are gone.

    The case starts its exec after that time: the exec's deadline falls no earlier than that
    time plus its ``timeout_seconds``.
    """
    await remove_files(session, *leftovers)
    return asyncio.get_running_loop().time()


async def sleep_until(at: float) -> None:
    """Sleep until ``at``, a time of the running loop's clock."""
    await asyncio.sleep(max(0.0, at - asyncio.get_running_loop().time()))
