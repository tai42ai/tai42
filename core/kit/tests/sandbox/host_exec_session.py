"""A fake session whose execs run as real processes on this host, its private directory there too."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from tai42_contract.sandbox import ExecResult, SandboxExecHandle

from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, run_host_process

from .fakes import FakeSandboxSession


class HostExecSession(FakeSandboxSession):
    """Runs every exec as a host process in :attr:`exec_dir`, under the host's ``PATH`` alone."""

    private_dir: ClassVar[Path]

    @property
    def private_dir_path(self) -> str:
        return str(self.private_dir)

    @property
    def exec_dir(self) -> str:
        return self.private_dir_path

    async def _spawn(self, argv: Sequence[str], *, stdin: bool) -> HostProcess:
        return await HostProcess.spawn(argv, cwd=self.exec_dir, env={"PATH": os.environ["PATH"]}, stdin=stdin)

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        process = await self._spawn(argv, stdin=stdin is not None)
        return await run_host_process(
            process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
        )

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        deadline = None if timeout_seconds is None else ExecDeadline.from_now(timeout_seconds)
        return HostExecHandle(await self._spawn(argv, stdin=True), deadline=deadline)
