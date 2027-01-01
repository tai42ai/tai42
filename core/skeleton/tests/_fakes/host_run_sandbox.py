"""A sandbox provider whose sessions run on this host: real commands over a real workspace directory.

The home is a map of files as the in-memory provider's, so a command finds nothing at ``HOME``. Every process a
session's commands started, one that left its command's process group among them, ends with the session's compute.
"""

from __future__ import annotations

import os
import shutil
import signal
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxDisk,
    SandboxError,
    SandboxExecHandle,
    SandboxPolicy,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, ProviderRef, run_host_process
from tai42_kit.sandbox.host_files import (
    list_host_directory,
    pack_host_directory,
    read_host_file,
    stat_host_path,
    unpack_into_host_directory,
    write_host_file,
)
from tai42_kit.sandbox.session import PathEntry
from tai42_kit.time_testing import poll_until

from tai42_skeleton.app.instance import build_app

from ..sandbox.in_memory_provider import InMemorySession
from ..sessions.conftest import PreparingSandbox

#: The environment variable every process of a compute carries, its value the compute's own.
_COMPUTE_VARIABLE = "TAI_TEST_COMPUTE"


class HostRunSession(InMemorySession):
    """A runtime session whose workspace and private directory are this host's, its commands run in them."""

    def __init__(self, *, sandbox: HostRunSandbox, **kwargs: Any) -> None:
        super().__init__(sandbox=sandbox, **kwargs)
        self._workspace = sandbox.workspace_directory(self.workspace_key)
        self._private = sandbox.root / "private" / self.id
        self._private.mkdir(parents=True)
        self._handles: list[HostExecHandle] = []

    @property
    def workspace_path(self) -> str:
        return str(self._workspace)

    @property
    def private_dir_path(self) -> str:
        return str(self._private)

    async def _spawn(self, argv: Sequence[str], *, cwd: str, stdin: bool) -> HostProcess:
        if self.ended:
            raise SandboxError("no compute of this session stands")
        env = {"PATH": os.environ["PATH"], _COMPUTE_VARIABLE: str(self._private)}
        return await HostProcess.spawn(argv, cwd=cwd, env=env, stdin=stdin)

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        marked = self._run_marker_command(list(argv))
        if marked is not None:
            return marked
        process = await self._spawn(argv, cwd=cwd, stdin=stdin is not None)
        return await run_host_process(
            process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
        )

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        deadline = None if timeout_seconds is None else ExecDeadline.from_now(timeout_seconds)
        handle = HostExecHandle(await self._spawn(argv, cwd=cwd, stdin=True), deadline=deadline)
        self._handles.append(handle)
        return handle

    async def end(self) -> None:
        """End every process of the compute; no command starts after."""
        self.ended = True
        for handle in self._handles:
            await handle.kill()
        await poll_until(self._killed_whole)

    def _killed_whole(self) -> bool:
        """Kill what is left of the compute; whether nothing was."""
        left = _processes_with(f"{_COMPUTE_VARIABLE}={self._private}")
        for pid in left:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        return not left

    async def _stat(self, path: str) -> PathEntry | None:
        return stat_host_path(path)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        await write_host_file(path, data)

    async def _get_file(self, path: str) -> bytes:
        return await read_host_file(path)

    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        await unpack_into_host_directory(path, tar_stream, root=self.workspace_path, host_path=lambda inside: inside)

    async def _get_directory(self, path: str) -> bytes:
        return await pack_host_directory(path)

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        return list_host_directory(path)


def _processes_with(variable: str) -> list[int]:
    """The running processes of this user whose environment holds ``variable``, ``<name>=<value>``."""
    found: list[int] = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            environment = (process / "environ").read_bytes()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if variable.encode() in environment.split(b"\0"):
            found.append(int(process.name))
    return found


class HostRunSandbox(PreparingSandbox):
    """The in-memory provider with prepared environments, its workspaces and commands this host's, under ``root``."""

    session_cls = HostRunSession

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root.resolve()

    def workspace_directory(self, workspace_key: str) -> Path:
        """The host directory that is the workspace of ``workspace_key``, there while its disk stands."""
        return self.root / "workspaces" / workspace_key

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        if disk == "workspace":
            self.workspace_directory(workspace_key).mkdir(parents=True)
        return await super()._make_disk(workspace_key, disk, spec)

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        if disk == "workspace" and workspace_key in self.disks:
            shutil.rmtree(self.workspace_directory(workspace_key))
        await super()._remove_disk(workspace_key, disk)

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        await self._end(str(provider_ref["id"]))
        return await super()._destroy_compute(provider_ref)

    async def end_computes(self) -> None:
        """End every compute's processes."""
        for compute_id in self.sessions:
            await self._end(compute_id)

    async def _end(self, compute_id: str) -> None:
        session = self.sessions[compute_id]
        assert isinstance(session, HostRunSession)
        await session.end()


@asynccontextmanager
async def host_run_sandbox(monkeypatch: pytest.MonkeyPatch, root: Path) -> AsyncIterator[HostRunSandbox]:
    """A bound app whose sandbox provider runs on this host under ``root``; its processes end with the context.

    The test has the ledger on ``ledger_redis`` and the reach on ``open_reach``.
    """
    provider = HostRunSandbox(root)
    provider.bind_policy(SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True))
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", provider)
        try:
            yield provider
        finally:
            await provider.end_computes()
