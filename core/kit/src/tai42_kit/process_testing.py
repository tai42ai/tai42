"""The host processes a test started: killed, ended, gone or alive, holding or awaiting a lock, computing.

A process is named by pid or process group, a thread by name; a lock is a ``flock`` or a POSIX record lock.
A kill sends ``SIGKILL``; a process or group already gone is the outcome asked for, never an error.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from tai42_kit.time_testing import condition_holds_within_bound, poll_until

__all__ = [
    "a_thread_named",
    "flock_pids",
    "kill_process",
    "kill_process_group",
    "loop_serves_while_a_descendant_computes",
    "posix_lock_pids",
    "process_exists",
    "process_group_alive",
    "process_has_ended",
    "process_is_gone",
    "process_stat_fields",
    "until_a_descendant_computes",
]

# The loop passes that show the loop serving: a loop a job holds makes none until the job ends.
_SERVING_PASSES = 3

# The states of a process that has exited and awaits its reaper: a zombie, or one being reaped.
_ENDED_STATES = frozenset({"Z", "X"})


def process_exists(pid: int) -> bool:
    """Whether the host process ``pid`` exists; one exited but not yet reaped, or another user owns, still does.

    No process has a number below one: ``kill`` reads such a number as a set of processes.
    """
    return pid > 0 and _signal_reaches(os.kill, pid)


async def process_is_gone(pid: int) -> bool:
    """Whether the host process ``pid`` is gone within ``WAIT_TIMEOUT_S``.

    A process that exited but is not yet reaped still exists, so ``pid`` is one its parent reaps
    (an orphan, reaped by init).
    """
    return await condition_holds_within_bound(lambda: not process_exists(pid))


def process_stat_fields(pid: int) -> list[str]:
    """The fields of process ``pid``'s ``stat`` after its command name, its state first; none once it is gone.

    The fields are read past the last ``)``, since the command name may hold any character.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):  # reaped before the open, or between the open and the read
        return []
    return stat.rpartition(")")[2].split()


def process_has_ended(pid: int) -> bool:
    """Whether process ``pid`` has ended: gone, or exited and awaiting its reaper."""
    fields = process_stat_fields(pid)
    return not fields or fields[0] in _ENDED_STATES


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
    """Whether any process of the process group ``group`` still exists, one another user owns among them.

    No group has a number below one: ``killpg`` reads ``0`` as this process's own group.
    """
    return group > 0 and _signal_reaches(os.killpg, group)


def _signal_reaches(send: Callable[[int, int], None], target: int) -> bool:
    """Whether ``send`` with no signal finds ``target``; a refusal to signal it means it exists."""
    try:
        send(target, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def flock_pids(path: Path) -> tuple[frozenset[int], frozenset[int]]:
    """The pids holding a ``flock`` on ``path``, and the pids blocked waiting for one."""
    return _lock_pids(path, "FLOCK")


def posix_lock_pids(path: Path) -> tuple[frozenset[int], frozenset[int]]:
    """The pids holding a POSIX record lock on ``path``, and the pids blocked waiting for one."""
    return _lock_pids(path, "POSIX")


def _lock_pids(path: Path, kind: str) -> tuple[frozenset[int], frozenset[int]]:
    """The pids holding and awaiting a ``kind`` lock on ``path``.

    ``path`` is opened ``O_PATH``: a plain descriptor closed here would release this process's own
    record locks on the file.
    """
    fd = os.open(path, os.O_PATH)
    try:
        fdinfo = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        subject = _file_identity(fdinfo, Path("/proc/self/mountinfo").read_text().splitlines())
    finally:
        os.close(fd)
    return _pids_locking(Path("/proc/locks").read_text().splitlines(), kind, subject)


def _file_identity(fdinfo: Iterable[str], mountinfo: Iterable[str]) -> str:
    """The ``<maj>:<min>:<inode>`` ``/proc/locks`` names the file of a descriptor's ``fdinfo`` by.

    ``/proc/locks`` names a file by its mount's superblock device and its inode; ``stat``'s device is
    another number on filesystems that give each subvolume its own.

    Raises:
        LookupError: ``mountinfo`` has no line for the descriptor's mount.
    """
    fields = dict(line.split(":\t", 1) for line in fdinfo if ":\t" in line)
    mount_id, inode = fields["mnt_id"], fields["ino"]
    for line in mountinfo:
        mount = line.split()
        if mount[0] == mount_id:
            major, minor = (int(number) for number in mount[2].split(":"))
            return f"{major:02x}:{minor:02x}:{inode}"
    raise LookupError(f"no mount {mount_id} in mountinfo")


def _pids_locking(lines: Iterable[str], kind: str, subject: str) -> tuple[frozenset[int], frozenset[int]]:
    """The pids holding a ``kind`` lock on the file ``subject``, and those blocked waiting for one.

    A ``/proc/locks`` line reads ``N: [-> ]KIND ADVISORY|MANDATORY READ|WRITE <pid> <maj>:<min>:<inode> <start> <end>``.

    ``->`` marks a request blocked behind the lock above it. A file is ``<maj>:<min>:<inode>``: an inode
    number is unique only within one filesystem.
    """
    holding: set[int] = set()
    waiting: set[int] = set()
    for line in lines:
        fields = line.split()[1:]
        blocked = bool(fields) and fields[0] == "->"
        fields = fields[1:] if blocked else fields
        if len(fields) >= 5 and fields[0] == kind and fields[4] == subject:
            (waiting if blocked else holding).add(int(fields[3]))
    return frozenset(holding), frozenset(waiting)


def _children(pid: int) -> list[int]:
    """The live child processes of ``pid``, from every one of its threads; none once it is gone."""
    children: list[int] = []
    try:
        tasks = list(Path(f"/proc/{pid}/task").iterdir())
    except FileNotFoundError:  # the process ended
        return children
    for task in tasks:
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
        fields = process_stat_fields(pid)
        if not fields:
            continue
        user, system = fields[11:13]
        ticks += int(user) + int(system)
        pending.extend(_children(pid))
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
