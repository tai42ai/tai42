"""The exec output bound on both doors.

Past ``TAI_SANDBOX_EXEC_OUTPUT_MAX_BYTES`` an exec ends and its result, or its interactive
stream's exit item, carries ``output_truncated`` with the bytes dropped — never a quietly
shorter output. A one-shot exec's output is kept to the bound by :class:`OneShotOutput`, whose
runner kills the exec at it; an interactive exec's stream is held to it by
:class:`BoundedExecHandle`, the exec killed at the bound and the rest of its stream drained and
counted as dropped. An interactive exec with no deadline is under no output bound.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from tai42_contract.sandbox import ExecResult, SandboxExecHandle, SandboxStreamChunk, SandboxStreamExit

from tai42_kit.sandbox.exec_deadline import timing_out_as


class OneShotOutput:
    """A one-shot exec's stdout and stderr, kept to the exec output bound in arrival order, and counted throughout.

    :attr:`bound_passed` is set the moment a chunk passes the bound, so a runner waits on it
    beside its read and ends the exec there.
    """

    def __init__(self, *, max_bytes: int) -> None:
        """Start with no output, keeping at most ``max_bytes`` of what is added."""
        self.stdout = bytearray()
        self.stderr = bytearray()
        # Every byte added, kept or not.
        self.stdout_len = 0
        self.stderr_len = 0
        self.bound_passed = asyncio.Event()
        self._max_bytes = max_bytes
        self._keeping = True

    def add(self, chunk: SandboxStreamChunk) -> None:
        """Count ``chunk``, and keep its bytes up to the bound unless :meth:`stop_keeping` was called."""
        buffer = self.stderr if chunk.stream == "stderr" else self.stdout
        if chunk.stream == "stderr":
            self.stderr_len += len(chunk.data)
        else:
            self.stdout_len += len(chunk.data)
        if not self._keeping:
            return
        room = self._max_bytes - len(self.stdout) - len(self.stderr)
        buffer.extend(chunk.data[: max(room, 0)])
        if len(chunk.data) > room:
            self.bound_passed.set()

    def stop_keeping(self) -> None:
        """Drop the output kept so far and keep none added after; the counts go on."""
        self._keeping = False
        self.stdout.clear()
        self.stderr.clear()

    def count_to(self, *, stdout_len: int, stderr_len: int) -> None:
        """Raise the counts to what the exec's source counted, the bytes a kill's close left unread among them."""
        self.stdout_len = max(self.stdout_len, stdout_len)
        self.stderr_len = max(self.stderr_len, stderr_len)

    @property
    def dropped(self) -> int:
        """The bytes counted and not kept."""
        return self.stdout_len + self.stderr_len - len(self.stdout) - len(self.stderr)

    def result(self, exit_code: int) -> ExecResult:
        """The exec's result from the kept output, marked truncated where the output passed the bound."""
        truncated = self.bound_passed.is_set()
        return ExecResult(
            exit_code=exit_code,
            stdout=bytes(self.stdout).decode("utf-8", "replace"),
            stderr=bytes(self.stderr).decode("utf-8", "replace"),
            output_truncated=truncated,
            output_bytes_dropped=self.dropped if truncated else 0,
        )


class BoundedExecHandle(SandboxExecHandle):
    """An interactive exec whose output stream holds the exec output bound, its timeout named by its whole time."""

    def __init__(self, inner: SandboxExecHandle, *, max_bytes: int, timeout_seconds: float) -> None:
        """Bound ``inner``'s output to ``max_bytes``; its timeout is raised as one of ``timeout_seconds``."""
        self._inner = inner
        self._max_bytes = max_bytes
        self._timeout_seconds = timeout_seconds
        self._output_iter: AsyncIterator[SandboxStreamChunk | SandboxStreamExit] | None = None

    async def write_stdin(self, data: bytes) -> None:
        """Deliver ``data`` to the exec's stdin."""
        await self._inner.write_stdin(data)

    async def close_stdin(self) -> None:
        """Signal end-of-input to the exec."""
        await self._inner.close_stdin()

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        """The exec's stream, cut at the bound, its exit item carrying the truncation, iterated once."""
        if self._output_iter is None:
            self._output_iter = self._bounded()
        return self._output_iter

    async def _bounded(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        seen = 0
        dropped = 0
        killed = False
        with timing_out_as(self._timeout_seconds):
            async for item in self._inner.output:
                if isinstance(item, SandboxStreamExit):
                    if killed:
                        yield item.model_copy(update={"output_truncated": True, "output_bytes_dropped": dropped})
                    else:
                        yield item
                    return
                if killed:
                    dropped += len(item.data)
                    continue
                room = self._max_bytes - seen
                if len(item.data) <= room:
                    seen += len(item.data)
                    yield item
                    continue
                if room > 0:
                    yield item.model_copy(update={"data": item.data[:room]})
                dropped += len(item.data) - max(room, 0)
                seen = self._max_bytes
                killed = True
                await self._inner.kill()

    async def kill(self) -> None:
        """Terminate the exec."""
        await self._inner.kill()
