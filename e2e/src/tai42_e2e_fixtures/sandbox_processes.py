"""The host processes one worker's execs run in one compute of the fake sandbox provider, and their end with it.

An exec is a child of the worker that started it, so each worker holds its own: a compute another worker removed
has no process left, and this worker's hold of it ends here at this worker's next listing.
"""

from __future__ import annotations

from collections.abc import Sequence

from tai42_contract.sandbox import SandboxActsFailedError, SandboxError
from tai42_kit.sandbox import HostExecHandle, HostProcess


class ComputeProcesses:
    """This worker's processes in the compute ``compute`` names, shared by every runtime session it builds of it."""

    def __init__(self, compute: str) -> None:
        self._compute = compute
        self._handles: set[HostExecHandle] = set()
        # Each process an exec spawned that may still run, with its command line.
        self._processes: dict[HostProcess, str] = {}
        self._ended = False

    def command_lines(self) -> list[str]:
        """The command line of every process still running."""
        return [line for process, line in self._processes.items() if process.running]

    def check_standing(self) -> None:
        """Raise :class:`SandboxError` once the compute has ended: no process starts in it after."""
        if self._ended:
            raise SandboxError(f"the compute {self._compute} has ended")

    async def hold(self, process: HostProcess, argv: Sequence[str]) -> None:
        """Hold ``process`` until it ends or the compute does; one the compute's end overtook is killed and refused."""
        self._processes = {held: line for held, line in self._processes.items() if held.running}
        self._processes[process] = " ".join(argv)
        if self._ended:
            await self.end()
            self.check_standing()

    def hold_handle(self, handle: HostExecHandle) -> None:
        """Hold an interactive exec's ``handle``, whose group may outlive its process, until the compute ends."""
        self._handles.add(handle)

    def drop(self, process: HostProcess) -> None:
        """Let a one-shot exec's finished ``process`` go."""
        self._processes.pop(process, None)

    async def end(self) -> None:
        """Kill every process, and whatever each left in its process group; none starts after.

        The kills that fail are raised together once every other is made, and are tried again by the next call.
        """
        self._ended = True
        errors: list[Exception] = []
        for handle in list(self._handles):
            try:
                await handle.kill()
            except Exception as error:
                errors.append(error)
            else:
                self._handles.discard(handle)
        for process in list(self._processes):
            try:
                await process.kill()
            except Exception as error:
                errors.append(error)
            else:
                self._processes.pop(process, None)
        if errors:
            raise SandboxActsFailedError(f"killing the processes of the compute {self._compute} failed", errors)


__all__ = ["ComputeProcesses"]
