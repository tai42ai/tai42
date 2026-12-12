"""The FIFO hold on a test's child: the write end is held once a reader is at the FIFO, and its close ends the read."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from pathlib import Path

from tai42_kit.time_testing import WAIT_TIMEOUT_S, poll_until

from .fifo_release import hold_the_reader, release_the_reader
from .sandbox.host.children import kernel_wait


@contextlib.asynccontextmanager
async def _a_child(*argv: str) -> AsyncIterator[asyncio.subprocess.Process]:
    child = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE)
    try:
        yield child
    finally:
        if child.returncode is None:
            child.kill()
            await asyncio.wait_for(child.wait(), WAIT_TIMEOUT_S)


async def test_a_reader_that_reaches_the_fifo_after_the_release_began_is_released(tmp_path: Path) -> None:
    fifo = tmp_path / "release"
    os.mkfifo(fifo)
    async with _a_child("sh", "-c", 'sleep 0.25; exec cat "$1"', "sh", str(fifo)) as reader:
        await release_the_reader(fifo)
        assert await asyncio.wait_for(reader.wait(), WAIT_TIMEOUT_S) == 0


async def test_a_reader_already_waiting_at_the_fifo_is_released(tmp_path: Path) -> None:
    fifo = tmp_path / "release"
    os.mkfifo(fifo)
    async with _a_child("cat", str(fifo)) as reader:
        await poll_until(lambda: kernel_wait(reader.pid) == "wait_for_partner")
        await release_the_reader(fifo)
        assert await asyncio.wait_for(reader.wait(), WAIT_TIMEOUT_S) == 0


async def test_the_held_write_end_reaches_the_reader_and_its_close_ends_the_read(tmp_path: Path) -> None:
    fifo = tmp_path / "release"
    os.mkfifo(fifo)
    async with _a_child("cat", str(fifo)) as reader:
        assert reader.stdout is not None
        end = await hold_the_reader(fifo)
        try:
            os.write(end, b"held\n")
            assert await asyncio.wait_for(reader.stdout.readline(), WAIT_TIMEOUT_S) == b"held\n"
        finally:
            os.close(end)
        assert await asyncio.wait_for(reader.wait(), WAIT_TIMEOUT_S) == 0
