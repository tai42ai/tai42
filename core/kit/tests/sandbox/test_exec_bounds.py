"""The bounded interactive exec: its stream cut at the bound, the exec killed there, the rest counted dropped."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

from tai42_contract.sandbox import SandboxExecHandle, SandboxStreamChunk, SandboxStreamExit

from tai42_kit.sandbox.exec_bounds import BoundedExecHandle

from ..stream_drain import drain  # noqa: TID252 shared across the suite's packages


class _ScriptedHandle(SandboxExecHandle):
    """An exec whose stream is ``items`` whatever its kill, which it counts."""

    def __init__(self, items: Sequence[SandboxStreamChunk | SandboxStreamExit]) -> None:
        self._items = items
        self._stream = self._output()
        self.kills = 0

    async def write_stdin(self, data: bytes) -> None:
        return None

    async def close_stdin(self) -> None:
        return None

    @property
    def output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        return self._stream

    async def _output(self) -> AsyncIterator[SandboxStreamChunk | SandboxStreamExit]:
        for item in self._items:
            yield item

    async def kill(self) -> None:
        self.kills += 1


async def test_output_that_arrives_after_the_kill_at_the_bound_is_counted_dropped() -> None:
    inner = _ScriptedHandle(
        [
            SandboxStreamChunk(stream="stdout", data=b"0123456789"),
            SandboxStreamChunk(stream="stderr", data=b"late!"),
            SandboxStreamExit(exit_code=-9),
        ]
    )

    items = [item async for item in BoundedExecHandle(inner, max_bytes=4, timeout_seconds=5).output]

    assert items == [
        SandboxStreamChunk(stream="stdout", data=b"0123"),
        SandboxStreamExit(exit_code=-9, output_truncated=True, output_bytes_dropped=11),
    ]
    assert inner.kills == 1


async def test_output_taken_up_in_several_goes_is_counted_whole_and_killed_at_the_bound() -> None:
    inner = _ScriptedHandle(
        [
            SandboxStreamChunk(stream="stdout", data=b"012"),
            SandboxStreamChunk(stream="stdout", data=b"345"),
            SandboxStreamChunk(stream="stdout", data=b"678"),
            SandboxStreamExit(exit_code=-9),
        ]
    )
    handle = BoundedExecHandle(inner, max_bytes=4, timeout_seconds=5)

    items = [await anext(handle.output) for _ in range(3)]

    assert items == [
        SandboxStreamChunk(stream="stdout", data=b"012"),
        SandboxStreamChunk(stream="stdout", data=b"3"),
        SandboxStreamExit(exit_code=-9, output_truncated=True, output_bytes_dropped=5),
    ]
    assert inner.kills == 1
    assert await drain(handle.output) == []
