"""The kit session — the ledger-backed handle every consumer receives, on every provider.

It owns every verb on a session and holds, for every provider, the exec output bound, the
put-file bound, the environment an exec runs under, the resolution of every file verb's ``path``
and of a relative ``cwd`` through the runtime's answers of what is at each path, their containment
in the workspace, a directory put's every member among them — the platform's
marker in no listing and no directory get, and a put or a get at its path refused —, what each file
verb does with what is at its path and the transfer timeout; it delegates each runtime act, at the
resolved path, to the provider's runtime session.

A handle holds no compute and no fact of its row that changes: each runtime act reads the row and
builds the runtime session from what the row records, so a handle works alike on every worker and
after a sleep and a wake.
"""

from __future__ import annotations

import asyncio
import contextlib
import tarfile
from collections.abc import AsyncIterator, Awaitable, Sequence
from typing import TYPE_CHECKING, Literal

from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDirEntry,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxNotADirectoryError,
    SandboxPlatformPathError,
    SandboxPolicy,
    SandboxPutFileBoundError,
    SandboxRefusedError,
    SandboxSession,
    SandboxSessionInfo,
    SandboxSessionNotRunningError,
)

from tai42_kit.sandbox.exec_bounds import BoundedExecHandle
from tai42_kit.sandbox.exec_channels import base_env_path, block_stdin, env_block, wrap_exec
from tai42_kit.sandbox.exec_deadline import ExecDeadline, starting_within, timing_out_as
from tai42_kit.sandbox.exec_kill import KILL_TIMEOUT_SECONDS
from tai42_kit.sandbox.path_walk import WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session_lifecycle import read_session_for_command
from tai42_kit.sandbox.session_marker import check_not_marker, entries_without_marker, is_marker_member
from tai42_kit.sandbox.tar_hard_links import hard_links_as_copies
from tai42_kit.sandbox.tar_members import check_tar_members, filter_tar_members
from tai42_kit.sandbox.tar_stream import directory_put_members
from tai42_kit.sandbox.verb_failures import failing_as_sandbox_error
from tai42_kit.utils.uncancellable_wait import finish_after_failure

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
        """The runtime session of the compute the row records now."""
        return await self._runtime_of(await self._sandbox.read_session(self._row_id))

    async def _runtime_of(self, row: SessionRow) -> ManagedSandboxSession:
        """The runtime session of the compute ``row`` records; a row whose compute is not up is refused."""
        if row.state != "running":
            raise SandboxSessionNotRunningError(row.id, row.state)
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
        deadline = ExecDeadline.from_now(timeout_seconds)
        runtime, workdir = await self._ready_within(deadline, cwd)
        command, prefix = _under_environment(runtime, argv, env)
        with timing_out_as(timeout_seconds):
            return await runtime._exec(
                command,
                cwd=workdir,
                stdin=prefix + (stdin or b"") if prefix else stdin,
                timeout_seconds=deadline.left(),
                max_output_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
            )

    @failing_as_sandbox_error
    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float | None,
    ) -> SandboxExecHandle:
        """Start ``argv`` interactively on the runtime session, its stream held to the exec output bound.

        With no deadline the stream is under no bound and the session's end is left as it is.
        """
        if timeout_seconds is None:
            runtime = await self._read_runtime()
            workdir = await self._workdir(runtime, cwd)
            return await self._start(runtime, argv, env, workdir=workdir, timeout_seconds=None)
        deadline = ExecDeadline.from_now(timeout_seconds)
        runtime, workdir = await self._ready_within(deadline, cwd)
        with timing_out_as(timeout_seconds):
            inner = await self._start(runtime, argv, env, workdir=workdir, timeout_seconds=deadline.left())
        max_bytes = self._sandbox.sandbox_settings().exec_output_max_bytes
        return BoundedExecHandle(inner, max_bytes=max_bytes, timeout_seconds=timeout_seconds)

    async def _start(
        self,
        runtime: ManagedSandboxSession,
        argv: Sequence[str],
        env: dict[str, SecretStr] | None,
        *,
        workdir: str,
        timeout_seconds: float | None,
    ) -> SandboxExecHandle:
        """The runtime's interactive exec of ``argv``, its environment delivered; one it did not reach is killed."""
        command, prefix = _under_environment(runtime, argv, env)
        inner = await runtime._exec_start(command, cwd=workdir, timeout_seconds=timeout_seconds)
        if prefix:
            try:
                await inner.write_stdin(prefix)
            except BaseException as failed:
                await finish_after_failure(
                    inner.kill(),
                    failed,
                    timeout_seconds=KILL_TIMEOUT_SECONDS,
                    what="the kill of the sandbox exec its environment did not reach",
                )
        return inner

    async def _ready_within(self, deadline: ExecDeadline, cwd: str | None) -> tuple[ManagedSandboxSession, str]:
        """The runtime session and the directory of a command that ends by ``deadline``, the session's end moved for it.

        A deadline that passes first is the command's timeout.
        """
        async with starting_within(deadline):
            row = await read_session_for_command(self._sandbox, self._row_id, run_seconds=deadline.timeout_seconds)
            runtime = await self._runtime_of(row)
            return runtime, await self._workdir(runtime, cwd)

    async def _workdir(self, runtime: ManagedSandboxSession, cwd: str | None) -> str:
        """The directory an exec runs in: the workspace root unset, an absolute ``cwd`` as given, else walked."""
        if cwd is None:
            return runtime.workspace_path
        if cwd.startswith("/"):
            return cwd
        walked = await walk_workspace_path(cwd, root=runtime.workspace_path, stat=runtime._stat)
        return walked.path

    async def _walked(self, runtime: ManagedSandboxSession, path: str) -> WalkedPath:
        """``path`` walked through the runtime's answers; one resolving to the platform's marker is refused."""
        walked = await walk_workspace_path(path, root=runtime.workspace_path, stat=runtime._stat)
        check_not_marker(walked.path, root=runtime.workspace_path, path=path)
        return walked

    @contextlib.asynccontextmanager
    async def _transfer_timeout(self, act: Literal["transfer", "listing"], path: str) -> AsyncIterator[None]:
        """Hold one file verb, from its row's read to its runtime act, to the transfer timeout."""
        timeout = self._sandbox.sandbox_settings().file_transfer_timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                yield
        except TimeoutError as exc:
            raise SandboxError(f"the {act} of {path} exceeded its {timeout}s timeout") from exc

    @failing_as_sandbox_error
    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        """Write ``data`` to the workspace ``path``; refused before it starts past the put-file bound.

        A path under a file is refused, and a put at a directory or at another kind than a regular file. With
        ``directory``, a path at something that is not a directory is refused, and before the runtime unpacks any of
        it ``data`` that is no tar stream, or holds a member :func:`check_tar_members` refuses. A hard link to an
        earlier member lands as a copy of it, which the bound counts; any other is refused.
        """
        limit = self._sandbox.sandbox_settings().put_file_max_bytes
        if len(data) > limit:
            raise SandboxPutFileBoundError(len(data), limit)
        async with self._transfer_timeout("transfer", path):
            runtime = await self._read_runtime()
            if directory:
                runtime.check_verb("_put_directory")
            walked = await self._walked(runtime, path)
            if walked.existing_directory is None:
                raise SandboxRefusedError(f"path {path!r} lies under a file")
            if directory:
                if walked.entry is not None and walked.entry.kind != "directory":
                    raise SandboxNotADirectoryError(path)
                members = await asyncio.to_thread(directory_put_members, data)
                rewritten = await asyncio.to_thread(hard_links_as_copies, members, data, limit=limit)
                if rewritten is not data:
                    # What is judged is what the runtime unpacks.
                    data = rewritten
                    members = await asyncio.to_thread(directory_put_members, data)
                landing = check_tar_members(members, path=walked.path, root=runtime.workspace_path, stat=runtime._stat)
                landed = await _named(landing, path=path)
                await _named(
                    runtime._put_directory(walked.path, data, existing_directory=walked.existing_directory), path=path
                )
                await _named(runtime._finish_directory_put(walked.path, landed), path=path)
                return
            if walked.entry is not None:
                _check_regular_file(walked.entry, path)
            await _named(runtime._put_file(walked.path, data, existing_directory=walked.existing_directory), path=path)

    @failing_as_sandbox_error
    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        """Read the workspace ``path``; with ``directory``, the directory as a tar stream without the marker.

        A path where nothing is is a miss. Without ``directory`` a directory, or another kind than a regular file, is
        refused; with it, anything that is not a directory.
        """
        async with self._transfer_timeout("transfer", path):
            runtime = await self._read_runtime()
            if directory:
                runtime.check_verb("_get_directory")
            walked = await self._walked(runtime, path)
            if walked.entry is None:
                raise SandboxFileNotFoundError(path)
            if not directory:
                _check_regular_file(walked.entry, path)
                return await _named(runtime._get_file(walked.path), path=path)
            if walked.entry.kind != "directory":
                raise SandboxNotADirectoryError(path)
            tar_stream = await _named(runtime._get_directory(walked.path), path=path)
        return await _without_marker(tar_stream, target=walked.path, root=runtime.workspace_path)

    @failing_as_sandbox_error
    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the workspace directory ``path``, the platform's marker never among them.

        A path where nothing is is a miss; one at something that is not a directory is refused.
        """
        async with self._transfer_timeout("listing", path):
            runtime = await self._read_runtime()
            runtime.check_verb("_list_dir")
            walked = await self._walked(runtime, path)
            if walked.entry is None:
                raise SandboxFileNotFoundError(path)
            if walked.entry.kind != "directory":
                raise SandboxNotADirectoryError(path)
            entries = await _named(runtime._list_dir(walked.path), path=path)
        return entries_without_marker(entries, target=walked.path, root=runtime.workspace_path)

    @failing_as_sandbox_error
    async def touch(self) -> None:
        """Refresh ``expires_at`` in the row."""
        await self._sandbox.touch_session(self._row_id)

    @failing_as_sandbox_error
    async def destroy(self, *, remove_workspace: bool = True) -> None:
        """``destroy_session`` on this handle's id."""
        await self._sandbox.destroy_session(self._row_id, remove_workspace=remove_workspace)


def _under_environment(
    runtime: ManagedSandboxSession, argv: Sequence[str], env: dict[str, SecretStr] | None
) -> tuple[list[str], bytes]:
    """The command running ``argv`` under the session's environment and ``env`` over it, and what its stdin opens with.

    An ``argv`` that names no command and an ``env`` no shell can carry are refused.
    """
    block = env_block(env or {})
    command = wrap_exec(argv, env_file=base_env_path(runtime.private_dir_path), block_length=len(block))
    return command, block_stdin(block)


async def _without_marker(tar_stream: bytes, *, target: str, root: str) -> bytes:
    """A runtime's tar of the directory ``target`` less the marker; one that is no tar raises :class:`SandboxError`."""

    async def whole() -> AsyncIterator[bytes]:
        yield tar_stream

    def is_marker(member: tarfile.TarInfo) -> bool:
        return is_marker_member(member.name, target=target, root=root)

    kept, _ = filter_tar_members(whole(), is_marker)
    return b"".join([piece async for piece in kept])


async def _named[T](work: Awaitable[T], *, path: str) -> T:
    """Run one act at the resolved path; its refusals name the caller's ``path``.

    A miss or a directory is one it finds at read time; the marker, a directory put's member landing at it.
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
