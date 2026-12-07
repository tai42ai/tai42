"""A compute job that holds its worker until the test releases it."""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

from tai42_kit.time_testing import poll_until

from ..fifo_release import release_the_reader  # noqa: TID252 shared across the suite's packages


@contextlib.asynccontextmanager
async def a_job_holding_its_worker(
    run: Callable[..., Awaitable[object]], scratch: Path
) -> AsyncIterator[asyncio.Future[object]]:
    """A job ``run`` sends that holds its worker until the block ends; the block is entered once the worker runs it.

    The job exits 0 once released.
    """
    started, release = scratch / "started", scratch / "release"
    os.mkfifo(release)
    job = asyncio.ensure_future(run(subprocess.call, ["sh", "-c", f'touch "{started}" && cat "{release}" >/dev/null']))
    try:
        await poll_until(started.exists)
        yield job
    finally:
        release_the_reader(release)
