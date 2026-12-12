"""The host processes a test started: killed, gone or alive, holding or awaiting a flock, computing; a thread by name.

A process is named by pid or process group. A kill sends ``SIGKILL``; a process or group already
gone is the outcome asked for, never an error.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
from pathlib import Path
from typing import Any

from tai42_kit.time_testing import condition_holds_within_bound, poll_until

__all__ = [
    "a_thread_named",
    "flock_pids",
    "kill_process",
    "kill_process_group",
    "loop_serves_while_a_descendant_computes",
    "process_group_alive",
    "process_is_gone",
    "until_a_descendant_computes",
]

# The loop passes that show the loop serving: a loop a job holds makes none until the job ends.
_SERVING_PASSES = 3


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def process_is_gone(pid: int) -> bool:
    """Whether the host process ``pid`` is gone within ``WAIT_TIMEOUT_S``.

    A process that exited but is not yet reaped still exists, so ``pid`` is one its parent reaps
    (an orphan, reaped by init).
    """
    return await condition_holds_within_bound(lambda: not _process_exists(pid))


def kill_process(pid: int) -> None:
    """Kill the host process ``pid`` with ``SIGKILL``; a process already gone is the outcome asked for."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)


def kill_process_group(pgid: int) -> None:
    """Kill every host process of group ``pgid`` with ``SIGKILL``; a group already gone is the outcome asked for."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


def a_thread_named(name: str) -> bool:
    """Whether a thread of this process named ``name`` is alive."""
    return any(thread.name == name for thread in threading.enumerate())


def process_group_alive(group: int) -> bool:
    """Whether any process of the process group ``group`` still exists."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    return True


def flock_pids(path: Path) -> tuple[frozenset[int], frozenset[int]]:
    """The pids holding a ``flock`` on ``path``, and the pids waiting for one, as ``/proc/locks`` lists them."""
    inode = str(path.stat().st_ino)
    holding: set[int] = set()
    waiting: set[int] = set()
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        waits = fields[1] == "->"
        kind, pid, device = fields[1 + waits], fields[4 + waits], fields[5 + waits]
        if kind == "FLOCK" and device.rsplit(":", 1)[1] == inode:
            (waiting if waits else holding).add(int(pid))
    return frozenset(holding), frozenset(waiting)


def _children(pid: int) -> list[int]:
    """The live child processes of ``pid``, from every one of its threads."""
    children: list[int] = []
    for task in Path(f"/proc/{pid}/task").iterdir():
        try:
            children.extend(int(child) for child in (task / "children").read_text().split())
        except FileNotFoundError:  # the thread ended while it was read
            continue
    return children


def _descendants_cpu_ticks() -> int:
    """The CPU clock ticks the live descendants of this process have used, as ``/proc`` lists them."""
    ticks = 0
    pending = _children(os.getpid())
    while pending:
        pid = pending.pop()
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pending.extend(_children(pid))
        except FileNotFoundError:  # the process ended while it was read
            continue
        user, system = stat.rsplit(")", 1)[1].split()[11:13]
        ticks += int(user) + int(system)
    return ticks


async def until_a_descendant_computes(job: asyncio.Future[Any]) -> None:
    """Return once a descendant process's CPU time grows while ``job`` runs, or once ``job`` ends."""
    before = _descendants_cpu_ticks()
    await poll_until(lambda: job.done() or _descendants_cpu_ticks() > before)


async def loop_serves_while_a_descendant_computes(job: asyncio.Future[Any]) -> bool:
    """Whether the running loop serves while a descendant process computes the running ``job``.

    ``job`` computes once its descendants' CPU time grows; the loop serves if it then makes
    ``_SERVING_PASSES`` passes before ``job`` ends. A job the loop or a thread holding the
    interpreter lock runs ends before the loop gets a pass. ``job`` is left running.
    """
    await until_a_descendant_computes(job)
    for _ in range(_SERVING_PASSES):
        if job.done():
            return False
        await asyncio.sleep(0)
    return not job.done()
