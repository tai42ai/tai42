"""A FIFO as a hold on a test's child: the child reads it, the test holds the write end once the child is at
it, and the write end's close ends the read."""

from __future__ import annotations

import errno
import os
from pathlib import Path

from tai42_kit.time_testing import poll_until


def _write_end_if_a_reader_holds(fifo: Path) -> int | None:
    """The write end of ``fifo`` when a reader holds it; ``None`` while none does."""
    try:
        return os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            return None
        raise


async def hold_the_reader(fifo: Path) -> int:
    """The write end of ``fifo``, opened once a reader holds it; its close ends the read.

    A non-blocking open for writing fails with ENXIO until a reader holds the FIFO.
    """
    ends: list[int] = []

    def a_reader_holds() -> bool:
        end = _write_end_if_a_reader_holds(fifo)
        if end is None:
            return False
        ends.append(end)
        return True

    await poll_until(a_reader_holds)
    return ends[0]


async def release_the_reader(fifo: Path) -> None:
    """End the read of ``fifo`` once a reader holds it."""
    os.close(await hold_the_reader(fifo))
