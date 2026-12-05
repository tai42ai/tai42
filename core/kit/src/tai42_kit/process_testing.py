"""The host processes a test started, by pid or process group: killed, and whether gone or alive, for tests.

A kill sends ``SIGKILL``; a process or group already gone is the outcome asked for, never an error.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

__all__ = ["kill_process", "kill_process_group", "process_group_alive", "process_is_gone"]

# How long a killed host process is given to be gone, and how often it is looked for.
_PROCESS_GONE_TIMEOUT_SECONDS = 5.0
_PROCESS_GONE_POLL_SECONDS = 0.05


async def process_is_gone(pid: int) -> bool:
    """Whether the host process ``pid`` is gone within the bound.

    A process that exited but is not yet reaped still exists, so ``pid`` is one its parent reaps
    (an orphan, reaped by init).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PROCESS_GONE_TIMEOUT_SECONDS
    while loop.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(_PROCESS_GONE_POLL_SECONDS)
    return False


def kill_process(pid: int) -> None:
    """Kill the host process ``pid`` with ``SIGKILL``; a process already gone is the outcome asked for."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def kill_process_group(pgid: int) -> None:
    """Kill every host process of group ``pgid`` with ``SIGKILL``; a group already gone is the outcome asked for."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


def process_group_alive(group: int) -> bool:
    """Whether any process of the process group ``group`` still exists."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True
