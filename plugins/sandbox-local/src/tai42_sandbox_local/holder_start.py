"""A namespace holder as its creator starts it: spawned, read until it reports, then kept or killed.

The holder is spawned in a session of its own and is never this process's to end by its own end: a
holder that was kept outlives the worker that started it, and any worker ends it by its identity.
The process spawned is reaped by a thread of its own, so none is left behind once the holder ends.
"""

from __future__ import annotations

import asyncio
import subprocess
import threading
from dataclasses import dataclass
from typing import IO, Final

from tai42_contract.sandbox import SandboxError

from tai42_sandbox_local.holder import KEEP, READY, HolderPlan, holder_argv, holder_pid

# How long a holder may take to set its namespaces up and report: local work of an instant.
HOLDER_READY_SECONDS: Final[float] = 30.0

_STDERR_BYTES = 64 * 1024


@dataclass(frozen=True)
class StartedHolder:
    """A holder that reported :data:`~tai42_sandbox_local.holder.READY`: the process spawned, and the holder's pid."""

    process: subprocess.Popen[bytes]
    pid: int

    def keep(self) -> None:
        """Tell the holder to keep its namespaces past this process's end, and let go of the process."""
        stdin = _pipe(self.process.stdin)
        try:
            stdin.write(f"{KEEP}\n".encode())
            stdin.flush()
        except OSError as exc:
            raise SandboxError(f"the namespace holder, process {self.pid}, could not be kept: {exc}") from exc
        finally:
            _close(self.process)

    async def kill(self) -> None:
        """Kill the holder before it was kept; it ends with the process spawned."""
        try:
            await _kill(self.process)
        finally:
            _close(self.process)


async def start_holder(unshare: str, plan: HolderPlan) -> StartedHolder:
    """Start a holder of ``plan`` and return it once it reported ready, ``unshare`` the tool's path.

    A holder that reports a failed step, ends, or does not report within :data:`HOLDER_READY_SECONDS`
    raises :class:`SandboxError` with what it said, having been killed.
    """
    try:
        process = subprocess.Popen(  # noqa: S603 - the provider's own command, no shell
            holder_argv(unshare, plan),
            cwd="/",
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise SandboxError(f"{unshare} cannot be started: {exc}") from exc
    threading.Thread(target=process.wait, name=f"reaper-{process.pid}", daemon=True).start()
    try:
        await _report(process)
        return StartedHolder(process=process, pid=holder_pid(process.pid))
    except BaseException as failed:
        try:
            await _kill(process)
        except SandboxError as left:
            failed.add_note(str(left))
        try:
            if isinstance(failed, _NotReadyError):
                said = SandboxError(await _said(process, report=failed.report))
                for note in getattr(failed, "__notes__", ()):
                    said.add_note(note)
                raise said from None
        finally:
            _close(process)
        if isinstance(failed, OSError):
            raise SandboxError(f"the namespace holder cannot be found: {failed}") from failed
        raise


class _NotReadyError(Exception):
    def __init__(self, report: str) -> None:
        super().__init__(report)
        self.report = report


async def _report(process: subprocess.Popen[bytes]) -> None:
    """Return once the holder's one line is :data:`READY`; any other raises :class:`_NotReadyError`."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(HOLDER_READY_SECONDS):
            line = await loop.run_in_executor(None, _pipe(process.stdout).readline)
    except TimeoutError:
        raise _NotReadyError(f"it did not report within {HOLDER_READY_SECONDS:g} s") from None
    report = " ".join(line.decode(errors="replace").split())
    if report != READY:
        raise _NotReadyError(report)


async def _said(process: subprocess.Popen[bytes], *, report: str) -> str:
    """What a holder that did not report ready said: its line, or how it ended with what it wrote on stderr."""
    if report:
        return report
    loop = asyncio.get_running_loop()
    stderr = await loop.run_in_executor(None, _pipe(process.stderr).read, _STDERR_BYTES)
    said = " ".join(stderr.decode(errors="replace").split())
    return f"it ended with {process.returncode} before it reported: {said}"


async def _kill(process: subprocess.Popen[bytes]) -> None:
    """Kill the process spawned and wait for its end; the holder, its child, is killed with it."""
    # A process already reaped is signalled nothing.
    process.kill()
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(HOLDER_READY_SECONDS):
            await loop.run_in_executor(None, process.wait)
    except TimeoutError as exc:
        raise SandboxError(f"the namespace holder's process {process.pid} did not end on its kill") from exc


def _pipe(pipe: IO[bytes] | None) -> IO[bytes]:
    if pipe is None:
        raise SandboxError("the namespace holder was started without its pipes")
    return pipe


def _close(process: subprocess.Popen[bytes]) -> None:
    """Close this process's ends of the holder's pipes."""
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None and not pipe.closed:
            try:
                pipe.close()
            except BrokenPipeError:
                continue
