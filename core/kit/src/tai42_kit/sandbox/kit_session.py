"""The kit session — the ledger-backed handle every consumer receives, on every provider.

It owns every verb on a session and holds, for every provider, the exec output bound, the
put-file bound, the resolution of every file verb's ``path`` and of a relative ``cwd`` through the
runtime's answers of what is at each path (:mod:`~tai42_kit.sandbox.path_walk`), their containment
in the workspace — the platform's marker in no listing and no directory get, and a put or a get at
its path refused —, what each file verb does with what is at its path and the transfer timeout; it
delegates each runtime act, at the resolved path, to the provider's runtime session.

A handle holds no compute and no fact of its row that changes: each runtime act reads the row and
builds the runtime session from what the row records, so a handle works alike on every worker and
after a sleep and a wake.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Sequence
from typing import TYPE_CHECKING

from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxPlatformPathError,
    SandboxPolicy,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionInfo,
)

from tai42_kit.sandbox.exec_bounds import BoundedExecHandle
from tai42_kit.sandbox.path_walk import WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session_marker import check_not_marker, entries_without_marker, without_marker
from tai42_kit.sandbox.tar_stream import check_tar_stream
from tai42_kit.sandbox.verb_failures import failing_as_sandbox_error

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.session import ManagedSandboxSession, PathEntry


class KitSandboxSession(SandboxSession):
    """One session's handle."""

    def __init__(
        self,
        *,
        sandbox: ManagedSandbox,
        row: SessionRow,
        policy: SandboxPolicy,
    ) -> None:
        """Bind the handle to ``row`` and the ``policy`` it runs under."""
        self._sandbox = sandbox
        self._row_id = row.id
        self._workspace_key = row.workspace_key
        self._durability = row.durability
        self._workspace_path = row.workspace_path
        self._policy = policy

    @property
    def id(self) -> str:
        """The session's ledger id."""
        return self._row_id

    @property
    def workspace_key(self) -> str:
        """The workspace key the session's row holds."""
        return self._workspace_key

    @property
    def durability(self) -> str:
        """The session row's durability."""
        return self._durability

    @property
    def policy(self) -> SandboxPolicy:
        """The policy the session runs under."""
        return self._policy

    @property
    def workspace_path(self) -> str:
        """The ABSOLUTE root path of the session's workspace."""
        if self._workspace_path is None:
            raise SandboxError(f"sandbox session {self._row_id} has no workspace path while it is creating")
        return self._workspace_path

    @failing_as_sandbox_error
    async def info(self) -> SandboxSessionInfo:
        """The session's observable state, read from its row."""
        return await self._sandbox.session_info(self._row_id)

    async def _read_runtime(self) -> ManagedSandboxSession:
        """The runtime session of the compute the row records now; a row whose compute is not up is refused."""
        row = await self._sandbox.read_session(self._row_id)
        if row.state != "running":
            raise SandboxRefusedError(f"session {row.id} is {row.state}: its compute is not up")
        return await self._sandbox.runtime_session(row)

    @failing_as_sandbox_error
    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
    ) -> ExecResult:
        """Run ``argv`` to completion on the runtime session, ended at the exec output bound."""
        runtime = await self._read_runtime()
        workdir = await self._workdir(runtime, cwd)
        return await runtime.exec(
            argv,
            cwd=workdir,
            env=env,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            output_max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
        )

    @failing_as_sandbox_error
    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        """Start ``argv`` interactively on the runtime session, its stream held to the exec output bound."""
        runtime = await self._read_runtime()
        workdir = await self._workdir(runtime, cwd)
        inner = await runtime.exec_start(argv, cwd=workdir, env=env, timeout_seconds=timeout_seconds)
        return BoundedExecHandle(inner, max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes)

    async def _workdir(self, runtime: ManagedSandboxSession, cwd: str | None) -> str:
        """The directory an exec runs in: the workspace root unset, an absolute ``cwd`` as given, else walked."""
        if cwd is None:
            return runtime.workspace_path
        if cwd.startswith("/"):
            return cwd
        walked = await walk_workspace_path(cwd, root=runtime.workspace_path, stat=runtime.stat_path)
        return walked.path

    async def _walked(self, runtime: ManagedSandboxSession, path: str) -> WalkedPath:
        """``path`` walked through the runtime's answers; one resolving to the platform's marker is refused."""
        walked = await walk_workspace_path(path, root=runtime.workspace_path, stat=runtime.stat_path)
        check_not_marker(walked.path, root=runtime.workspace_path, path=path)
        return walked

    @contextlib.asynccontextmanager
    async def _transfer_timeout(self, *, verb: str, path: str) -> AsyncIterator[None]:
        """Hold one file verb, from its row's read to its runtime act, to the transfer timeout."""
        timeout = self._sandbox.sandbox_settings().file_transfer_timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                yield
        except TimeoutError as exc:
            raise SandboxError(f"{verb} of {path!r} exceeded the {timeout}s transfer timeout") from exc

    @failing_as_sandbox_error
    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        """Write ``data`` to the workspace ``path``; refused before it starts past the put-file bound.

        A path under a file is refused, and a put at a directory or at another kind than a regular file. With
        ``directory``, ``data`` that is no tar stream is refused before the runtime unpacks any of it, and a path
        at something that is not a directory is refused.
        """
        limit = self._sandbox.sandbox_settings().put_file_max_bytes
        if len(data) > limit:
            raise SandboxPutFileBoundError(len(data), limit)
        async with self._transfer_timeout(verb="put_file", path=path):
            runtime = await self._read_runtime()
            if directory:
                runtime.check_verb("put_directory")
            walked = await self._walked(runtime, path)
            if walked.existing_directory is None:
                raise SandboxRefusedError(f"path {path!r} lies under a file")
            if directory:
                if walked.entry is not None and walked.entry.kind != "directory":
                    raise _not_a_directory(path)
                await asyncio.to_thread(check_tar_stream, data)
                await _named(runtime.put_directory(walked.path, data), path=path)
                return
            if walked.entry is not None:
                _check_regular_file(walked.entry, path)
            await _named(runtime.put_file(walked.path, data, existing_directory=walked.existing_directory), path=path)

    @failing_as_sandbox_error
    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        """Read the workspace ``path``; with ``directory``, the directory as a tar stream without the marker.

        A path where nothing is is a miss. Without ``directory`` a directory, or another kind than a regular file, is
        refused; with it, anything that is not a directory.
        """
        async with self._transfer_timeout(verb="get_file", path=path):
            runtime = await self._read_runtime()
            if directory:
                runtime.check_verb("get_directory")
            walked = await self._walked(runtime, path)
            if walked.entry is None:
                raise SandboxFileNotFoundError(path)
            if not directory:
                _check_regular_file(walked.entry, path)
                return await _named(runtime.get_file(walked.path), path=path)
            if walked.entry.kind != "directory":
                raise _not_a_directory(path)
            tar_stream = await _named(runtime.get_directory(walked.path), path=path)
        return await asyncio.to_thread(without_marker, tar_stream, target=walked.path, root=runtime.workspace_path)

    @failing_as_sandbox_error
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the workspace directory ``path``, the platform's marker never among them.

        A path where nothing is is a miss; one at something that is not a directory is refused.
        """
        async with self._transfer_timeout(verb="list_dir", path=path):
            runtime = await self._read_runtime()
            runtime.check_verb("list_dir")
            walked = await self._walked(runtime, path)
            if walked.entry is None:
                raise SandboxFileNotFoundError(path)
            if walked.entry.kind != "directory":
                raise _not_a_directory(path)
            entries = await _named(runtime.list_dir(walked.path), path=path)
        return entries_without_marker(entries, target=walked.path, root=runtime.workspace_path)

    @failing_as_sandbox_error
    async def touch(self) -> None:
        """Refresh ``expires_at`` in the row."""
        await self._sandbox.touch_session(self._row_id)

    @failing_as_sandbox_error
    async def destroy(self, *, remove_workspace: bool = True) -> None:
        """``destroy_session`` on this handle's id."""
        await self._sandbox.destroy_session(self._row_id, remove_workspace=remove_workspace)


async def _named[T](work: Awaitable[T], *, path: str) -> T:
    """Run one runtime act; its refusals name the caller's ``path``.

    A miss or a directory is one it finds at read time; the marker, a directory put's entry landing at it.
    """
    try:
        return await work
    except SandboxFileNotFoundError as missing:
        raise SandboxFileNotFoundError(path) from missing
    except SandboxIsADirectoryError as a_directory:
        raise SandboxIsADirectoryError(path) from a_directory
    except SandboxPlatformPathError as platform_s:
        raise SandboxPlatformPathError(path) from platform_s


def _check_regular_file(entry: PathEntry, path: str) -> None:
    """Refuse ``path`` where the ``entry`` it walked to is a directory or another kind than a regular file."""
    if entry.kind == "directory":
        raise SandboxIsADirectoryError(path)
    if entry.kind != "file":
        raise SandboxRefusedError(f"path {path!r} is not a regular file")


def _not_a_directory(path: str) -> SandboxRefusedError:
    return SandboxRefusedError(f"path {path!r} is not a directory")
