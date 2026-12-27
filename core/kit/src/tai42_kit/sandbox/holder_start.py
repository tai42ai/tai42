"""A compute's holder as its creator starts it: spawned, read until it reports, then kept or killed.

Once set up, the holder writes one line to its stdout: its ready line, or what failed. It then reads
one line from its stdin: its keep line, after which it outlives its creator, or the end of it, at which
it exits; the two lines are the holder program's own. It is spawned in a session of its own and is
never this process's to end by its own end: a holder that was kept outlives the worker that started
it, and any worker ends it by its identity. The process spawned is reaped by a thread of its own, so
none is left behind once the holder ends.
"""

from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Final

from tai42_contract.sandbox import SandboxError

# How long a holder may take to set up and report: local work of an instant.
HOLDER_READY_SECONDS: Final[float] = 30.0

_STDERR_BYTES = 64 * 1024


@dataclass(frozen=True)
class StartedHolder:
    """A holder that reported ready: the process spawned, the holder's pid, its name and its keep line."""

    process: subprocess.Popen[bytes]
    pid: int
    name: str
    keep_line: str

    def keep(self) -> None:
        """Tell the holder to outlive this process, and let go of the process."""
        stdin = _pipe(self.process.stdin, self.name)
        try:
            stdin.write(f"{self.keep_line}\n".encode())
            stdin.flush()
        except OSError as exc:
            raise SandboxError(f"{self.name}, process {self.pid}, could not be kept: {exc}") from exc
        finally:
            _close(self.process)

    async def kill(self) -> None:
        """Kill the holder before it was kept; it ends with the process spawned."""
        try:
            await _kill(self.process, self.name)
        finally:
            _close_aside(self.process)


async def start_holder(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    holder_pid: Callable[[int], int],
    name: str,
    ready_line: str,
    keep_line: str,
) -> StartedHolder:
    """Start ``argv`` under ``env`` and return the holder once it reported ``ready_line``.

    ``argv`` is the holder, or a process the holder ends with; ``holder_pid`` gives the holder's pid
    from the pid of the process spawned, read once the holder reported; ``name`` is what the holder
    is called in an error; ``keep_line`` is the line :meth:`StartedHolder.keep` writes. A holder that
    reports a failed step, ends, or does not report within :data:`HOLDER_READY_SECONDS` raises
    :class:`SandboxError` with what it said, having been killed.
    """
    try:
        process = subprocess.Popen(  # noqa: S603 - the caller's own command, no shell
            argv,
            cwd="/",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise SandboxError(f"{argv[0]} cannot be started: {exc}") from exc
    threading.Thread(target=process.wait, name=f"reaper-{process.pid}", daemon=True).start()
    try:
        await _report(process, name, ready_line)
        return StartedHolder(process=process, pid=holder_pid(process.pid), name=name, keep_line=keep_line)
    except BaseException as failed:
        try:
            await _kill(process, name)
        except SandboxError as left:
            failed.add_note(str(left))
        try:
            if isinstance(failed, _NotReadyError):
                said = SandboxError(await _said(process, name, report=failed.report))
                for note in getattr(failed, "__notes__", ()):
                    said.add_note(note)
                raise said from None
        finally:
            _close_aside(process)
        if isinstance(failed, OSError):
            raise SandboxError(f"{name} cannot be found: {failed}") from failed
        raise


class _NotReadyError(Exception):
    def __init__(self, report: str) -> None:
        super().__init__(report)
        self.report = report


async def _report(process: subprocess.Popen[bytes], name: str, ready_line: str) -> None:
    """Return once the holder's one line is ``ready_line``; any other raises :class:`_NotReadyError`."""
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(HOLDER_READY_SECONDS):
            line = await loop.run_in_executor(None, _pipe(process.stdout, name).readline)
    except TimeoutError:
        raise _NotReadyError(f"it did not report within {HOLDER_READY_SECONDS:g} s") from None
    report = " ".join(line.decode(errors="replace").split())
    if report != ready_line:
        raise _NotReadyError(report)


async def _said(process: subprocess.Popen[bytes], name: str, *, report: str) -> str:
    """What a holder that did not report ready said: its line, or how it ended with what it wrote on stderr."""
    if report:
        return report
    loop = asyncio.get_running_loop()
    stderr = await loop.run_in_executor(None, _pipe(process.stderr, name).read, _STDERR_BYTES)
    said = " ".join(stderr.decode(errors="replace").split())
    return f"it ended with {process.returncode} before it reported: {said}"


async def _kill(process: subprocess.Popen[bytes], name: str) -> None:
    """Kill the process spawned and wait for its end."""
    # A process already reaped is signalled nothing.
    process.kill()
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(HOLDER_READY_SECONDS):
            await loop.run_in_executor(None, process.wait)
    except TimeoutError as exc:
        raise SandboxError(f"{name}'s process {process.pid} did not end on its kill") from exc


def _pipe(pipe: IO[bytes] | None, name: str) -> IO[bytes]:
    if pipe is None:
        raise SandboxError(f"{name} was started without its pipes")
    return pipe


def _close_aside(process: subprocess.Popen[bytes]) -> None:
    """:func:`_close` in a thread of its own.

    Closing a pipe waits for a read of it, which lasts while a process holds the pipe's other end.
    """
    threading.Thread(target=_close, args=(process,), name=f"closer-{process.pid}", daemon=True).start()


def _close(process: subprocess.Popen[bytes]) -> None:
    """Close this process's ends of the holder's pipes."""
    for pipe in (process.stdin, process.stdout, process.stderr):
        if pipe is not None and not pipe.closed:
            try:
                pipe.close()
            except BrokenPipeError:
                continue
