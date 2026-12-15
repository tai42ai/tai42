"""The session of a local compute: its execs inside the holder's namespaces, its files from the host.

``LocalSandboxSession`` implements the kit's runtime primitives. Every exec enters the session's
namespaces through its :class:`~tai42_sandbox_local.namespace_entry.NamespaceEntry`, as a
:class:`~tai42_kit.sandbox.HostProcess` (its interactive exec a :class:`~tai42_kit.sandbox.HostExecHandle`)
spawned with the provider's ``PATH`` alone: what else a command runs under is the kit's, through the exec's
own channels. The paths an exec sees are the session's root's; the files door is the provider's own process,
outside the namespaces, so it acts on the host directory mounted at the workspace's path.

The containment of every path and relative ``cwd`` is the kit's. Every host error surfaces as a typed
:class:`~tai42_contract.sandbox.SandboxError`. A kill reaches a process group only while the kit's anchor
holds it (:class:`~tai42_kit.sandbox.HostProcess`), so a released group is never signalled and a kill is
never a shot at a reused id.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import TYPE_CHECKING

from tai42_contract.sandbox import ExecResult, SandboxDirEntry, SandboxError, SandboxExecHandle
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, ManagedSandboxSession, run_host_process
from tai42_kit.sandbox.host_files import (
    list_host_directory,
    pack_host_directory,
    read_host_file,
    stat_host_path,
    unpack_into_host_directory,
    write_host_file,
)
from tai42_kit.sandbox.session import PathEntry

from tai42_sandbox_local.execs import ComputeExecs
from tai42_sandbox_local.namespace_entry import NamespaceEntry
from tai42_sandbox_local.session_root import SCRATCH_MOUNT, WORKSPACE_MOUNT

if TYPE_CHECKING:
    from tai42_sandbox_local.provider import LocalSandbox


class LocalSandboxSession(ManagedSandboxSession):
    """One session of a compute directory: its execs in the holder's namespaces, its workspace a host directory.

    Its ``id`` is its compute directory.
    """

    def __init__(
        self,
        *,
        sandbox: LocalSandbox,
        session_id: str,
        entry: NamespaceEntry,
        workspace_disk: str,
        home_path: str,
        base_path: str,
        execs: ComputeExecs,
    ) -> None:
        """Bind the session to its namespaces' ``entry``, the host directory ``workspace_disk`` and ``execs``.

        ``workspace_disk`` is the directory mounted at the workspace's path, with no symbolic link on it.
        Every exec is spawned with ``base_path`` as its ``PATH``.
        """
        super().__init__(sandbox=sandbox, session_id=session_id)
        self._entry = entry
        self._workspace_disk = workspace_disk
        self._home_path = home_path
        self._env = {"PATH": base_path}
        self._execs = execs

    @property
    def workspace_path(self) -> str:
        """Where the workspace is mounted in the session's root."""
        return WORKSPACE_MOUNT

    @property
    def home_path(self) -> str:
        """Where the home is mounted in the session's root: the home path the session's row names."""
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        """The session root's own ``tmpfs``, which dies with the holder's mount namespace."""
        return SCRATCH_MOUNT

    def _host_path(self, path: str) -> str:
        """The host path of the workspace path ``path``, as the kit resolved it."""
        if path == WORKSPACE_MOUNT:
            return self._workspace_disk
        inside = path.removeprefix(f"{WORKSPACE_MOUNT}/")
        if inside == path:
            raise SandboxError(f"path {path!r} is outside the workspace of session {self.id}")
        return os.path.join(self._workspace_disk, inside)

    # -- exec ---------------------------------------------------------------------

    async def _spawn(self, argv: Sequence[str], *, cwd: str, stdin: bool) -> HostProcess:
        """Spawn ``argv`` in the session's namespaces, in ``cwd``, in its own process group anchored by the kit.

        A spawn the host refuses raises a typed error naming the tool that enters the namespaces.
        """
        with self._entry.opened() as namespaces:
            command = self._entry.command(namespaces, cwd=cwd, argv=argv)
            try:
                return await HostProcess.spawn(
                    command, cwd="/", env=self._env, stdin=stdin, pass_fds=namespaces.descriptors
                )
            except (OSError, ValueError) as exc:
                raise SandboxError(f"sandbox exec could not spawn {command[0]!r}: {exc}") from exc

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        """Run ``argv`` to completion and return its :class:`ExecResult`.

        A host-side timeout kills the process and raises :class:`SandboxExecTimeoutError`; output past
        ``max_output_bytes`` kills it and returns its result kept to the bound, marked truncated; any
        other failure (a failed stdin write, a cancelled call, the compute's end) kills it and propagates.
        """

        async def _run() -> ExecResult:
            process = await self._spawn(argv, cwd=cwd, stdin=stdin is not None)
            return await run_host_process(
                process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
            )

        return await self._execs.run(_run)

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float) -> SandboxExecHandle:
        """Start ``argv`` as a live interactive subprocess and return its :class:`SandboxExecHandle`.

        The exec's ``timeout_seconds`` deadline is fixed as it is spawned, so the handle's output
        is bounded by what is left of it whenever the caller first reads.
        """
        deadline = ExecDeadline.from_now(timeout_seconds)

        async def _launch() -> HostExecHandle:
            process = await self._spawn(argv, cwd=cwd, stdin=True)
            return HostExecHandle(process, deadline=deadline)

        return await self._execs.start(_launch)

    # -- files --------------------------------------------------------------------

    async def _stat(self, path: str) -> PathEntry | None:
        """What is at ``path``, its last component not followed, a link answered with its own target."""
        return stat_host_path(self._host_path(path))

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        """Write ``data`` to the regular file at ``path``, its missing directories made."""
        await write_host_file(self._host_path(path), data)

    async def _get_file(self, path: str) -> bytes:
        """Read the regular file at ``path``."""
        return await read_host_file(self._host_path(path))

    async def _put_directory(self, path: str, tar_stream: bytes) -> None:
        """Land every member of ``tar_stream`` under the directory ``path`` as it is."""
        await unpack_into_host_directory(self._host_path(path), tar_stream)

    async def _get_directory(self, path: str) -> bytes:
        """The directory ``path`` as a tar stream of every entry, its members ``.`` and ``./…``."""
        return await pack_host_directory(self._host_path(path))

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        """Every entry of the directory ``path``, each read as it is."""
        return list_host_directory(self._host_path(path))
