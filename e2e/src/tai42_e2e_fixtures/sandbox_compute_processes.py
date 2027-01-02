"""Every process of a fake compute, found by the compute its environment names, and their end.

An exec's process group does not hold a descendant that left it (``setsid``), and the worker that ran the
exec may be gone, so each exec's environment carries its compute directory in :data:`COMPUTE_VARIABLE`,
which every descendant inherits. A program started with an environment of its own making is not found.
"""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from tai42_contract.sandbox import SandboxError
from tai42_kit.sandbox import ComputeHolder

from tai42_e2e_waiting import WaitTimeoutError, wait_for_async

#: The variable of an exec's environment that names its compute directory.
COMPUTE_VARIABLE: Final = "SANDBOX_FAKE_COMPUTE"

_ENTRY: Final = f"{COMPUTE_VARIABLE}=".encode()
_END_WAIT_SECONDS: Final = 10.0
_POLL_SECONDS: Final = 0.02


async def end_compute_processes(directory: Path) -> None:
    """Kill every process of the compute at ``directory``, and return once none runs."""
    await _end_processes(lambda compute: compute == directory)


async def end_processes_under(root: Path) -> list[ComputeProcess]:
    """Kill every process of a compute that lies under ``root``, and return, once none runs, those it killed whose
    compute was gone: no compute's end reaches them."""
    ended = await _end_processes(lambda compute: root in compute.parents)
    return [process for process in ended if not process.compute.exists()]


async def end_fallen_processes(parent: Path) -> None:
    """Kill every process of a compute that lay in ``parent`` and is gone, and return once none runs."""
    await _end_processes(lambda compute: compute.parent == parent and not compute.exists())


async def _end_processes(of: Callable[[Path], bool]) -> list[ComputeProcess]:
    ended: dict[ComputeHolder, ComputeProcess] = {}
    found: list[ComputeProcess] = []

    async def none_runs() -> bool:
        # Read again after each kill: a process may have started another one meanwhile.
        found[:] = _processes(of)
        ended.update({process.holder: process for process in found})
        for process in found:
            # The pid may be another process's by now.
            if process.holder.stands():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(process.holder.pid, signal.SIGKILL)
        return not found

    try:
        # A killed process that is no child gives no signal of its end.
        await wait_for_async(none_runs, deadline=_END_WAIT_SECONDS, interval=_POLL_SECONDS)
    except WaitTimeoutError as exc:
        pids = ", ".join(str(process.holder.pid) for process in found)
        raise SandboxError(
            f"the compute's processes {pids} still run {_END_WAIT_SECONDS:g} seconds after their kill"
        ) from exc
    return list(ended.values())


@dataclass(frozen=True, slots=True)
class ComputeProcess:
    """A process of a fake compute, by its identity, and the compute its environment names."""

    holder: ComputeHolder
    compute: Path

    def describe_leak(self) -> str:
        """This process named as a leak: it ran at teardown while its compute was gone."""
        return f"process {self.holder.pid} of the gone fake compute {self.compute} still ran at teardown (leak)"


def _processes(of: Callable[[Path], bool]) -> list[ComputeProcess]:
    """Each running process whose environment names a compute ``of`` takes, by its identity."""
    found: list[ComputeProcess] = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        compute = _compute_of(int(entry))
        if compute is None or not of(compute):
            continue
        # One that ended since its environment was read has no identity.
        with contextlib.suppress(SandboxError):
            found.append(ComputeProcess(ComputeHolder.of_process(int(entry)), compute))
    return found


def _compute_of(pid: int) -> Path | None:
    """The compute directory the process's environment names, ``None`` where it names none."""
    try:
        environment = Path(f"/proc/{pid}/environ").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        # Ended, or another user's: no exec of this provider's.
        return None
    for variable in environment.split(b"\0"):
        if variable.startswith(_ENTRY):
            return Path(os.fsdecode(variable.removeprefix(_ENTRY)))
    return None
