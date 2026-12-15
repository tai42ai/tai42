"""The execs one worker started in one compute, and their end with it.

An exec is a child of the worker that started it, so each worker ends its own: a compute another
worker removed leaves this worker's execs to this worker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

from tai42_contract.sandbox import ExecResult, SandboxActsFailedError, SandboxError
from tai42_kit.sandbox import HostExecHandle


class ComputeExecs:
    """This worker's execs in the compute ``compute`` names, shared by every runtime session it builds of it."""

    def __init__(self, compute: str) -> None:
        """Start with no exec."""
        self._compute = compute
        self._one_shots: set[asyncio.Task[ExecResult]] = set()
        self._handles: set[HostExecHandle] = set()
        self._ended = False

    async def run(self, work: Callable[[], Coroutine[Any, Any, ExecResult]]) -> ExecResult:
        """Run the one-shot exec ``work`` to its result; the compute's end cancels it and raises here."""
        self._check_standing()
        task = asyncio.create_task(work())
        self._one_shots.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if task.cancelled() and (caller is None or caller.cancelling() == 0):
                raise self._gone() from None
            raise
        finally:
            self._one_shots.discard(task)

    async def start(self, launch: Callable[[], Awaitable[HostExecHandle]]) -> HostExecHandle:
        """Start the interactive exec ``launch`` gives; one the compute's end overtook is killed and refused."""
        self._check_standing()
        handle = await launch()
        self._handles.add(handle)
        if self._ended:
            await self.end()
            raise self._gone()
        return handle

    async def end(self) -> None:
        """Kill every exec, each with what it left running in its process group; no exec starts after.

        The kills that fail are raised together once every other is made, and are tried again by the next call.
        """
        self._ended = True
        one_shots = list(self._one_shots)
        for task in one_shots:
            task.cancel()
        if one_shots:
            # Each one's outcome is its caller's, who awaits it.
            await asyncio.wait(one_shots)
        errors: list[Exception] = []
        for handle in list(self._handles):
            try:
                await handle.kill()
            except Exception as error:
                errors.append(error)
            else:
                self._handles.discard(handle)
        if errors:
            raise SandboxActsFailedError(f"killing the execs of the compute {self._compute} failed: {errors!r}", errors)

    def _check_standing(self) -> None:
        if self._ended:
            raise self._gone()

    def _gone(self) -> SandboxError:
        return SandboxError(f"the compute {self._compute} has ended")
