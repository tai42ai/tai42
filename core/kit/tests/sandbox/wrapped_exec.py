"""A sandbox exec wrapper script run under a real shell for a test, its process groups killed at the test's end."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from tai42_kit.process_testing import kill_process_group
from tai42_kit.time_testing import WAIT_TIMEOUT_S


@contextlib.asynccontextmanager
async def wrapped_exec(
    script: str,
    directory: Path,
    exec_id: str,
    *argv: str,
    launch: Callable[[list[str]], list[str]] | None = None,
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Run ``argv`` under the wrapper ``script`` as a session leader, its output on pipes, its groups killed on exit.

    The wrapper's shell argv is run by ``launch``'s if given. ``script`` keeps its pidfile in
    ``directory`` (``tai-exec.<exec_id>``). The exit kills the
    wrapper's group and the argv's own group that pidfile names, so a block that fails before a
    kill reached the argv fails with its own error. It then reads the output to its end, so its
    pipes are closed once every process holding them is gone; a process still holding them
    fails the test once :data:`WAIT_TIMEOUT_S` passes.
    """
    command = ["sh", "-c", script, exec_id, *argv]
    proc = await asyncio.create_subprocess_exec(
        *(command if launch is None else launch(command)),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield proc
    finally:
        groups = [proc.pid]
        # A pidfile not yet written, or removed at the wrapper's end, names no group left to kill.
        with contextlib.suppress(FileNotFoundError):
            groups.append(int((directory / f"tai-exec.{exec_id}").read_text()))
        for group in groups:
            kill_process_group(group)
        await asyncio.wait_for(proc.communicate(), WAIT_TIMEOUT_S)
