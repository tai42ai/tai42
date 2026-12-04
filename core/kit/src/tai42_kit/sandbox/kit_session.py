"""The kit session — the ledger-backed handle every consumer receives, on every provider.

It owns every verb on a session and holds, for every provider, the exec output bound, the
put-file bound, the resolution of every file verb's ``path`` and of a relative ``cwd`` through the
runtime's answers of what is at each path (:mod:`~tai42_kit.sandbox.path_walk`), their containment
in the workspace — the platform's marker in no listing and no directory get, and a put or a get at
its path refused —, what each file verb does with what is at its path, the transfer timeout and the
tracking of every exec it started; it delegates each runtime act, at the resolved path, to the
provider's runtime session, which it alone holds.

A kit session is the OWNER's handle where this worker created its runtime session; it is no
owner fact of the row. Ended — the session's sleep, destroy, reap, the walk's act on its row, or
a read that finds its row no longer the running row it was built on — it drops the runtime
session and nothing else. A READER's handle is the one ``get_session`` hands
out on a worker that does not hold the runtime session. A runtime act and ``touch`` run only on
the owner's handle while this worker holds the runtime session; elsewhere they are refused.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Sequence
from typing import TYPE_CHECKING

from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxActsFailedError,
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
    SandboxSessionNotHeldError,
)

from tai42_kit.sandbox.exec_bounds import BoundedExecHandle
from tai42_kit.sandbox.path_walk import WalkedPath, walk_workspace_path
from tai42_kit.sandbox.session_marker import check_not_marker, entries_without_marker, without_marker
from tai42_kit.sandbox.tar_stream import check_tar_stream

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.session import ManagedSandboxSession, PathEntry


class KitSandboxSession(SandboxSession):
    """One session's handle: an owner's, holding the runtime session, or a reader's."""

    def __init__(
        self,
        *,
        sandbox: ManagedSandbox,
        row: SessionRow,
        policy: SandboxPolicy,
        runtime: ManagedSandboxSession | None = None,
    ) -> None:
        """Bind the handle to ``row`` and the ``policy`` it runs under; an owner's handle carries its ``runtime``."""
        self._sandbox = sandbox
        self._row_id = row.id
        self._workspace_key = row.workspace_key
        self._durability = row.durability
        self._workspace_path = row.workspace_path
        self._create_id = row.create_id
        self._policy = policy
        self._runtime = runtime
        self._handles: set[SandboxExecHandle] = set()
        self._one_shots: set[asyncio.Future[ExecResult]] = set()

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
        if self._runtime is not None:
            return self._runtime.workspace_path
        if self._workspace_path is None:
            raise SandboxError(f"sandbox session {self._row_id} has no workspace path while it is creating")
        return self._workspace_path

    async def info(self) -> SandboxSessionInfo:
        """The session's observable state, read from its row on any handle."""
        return await self._sandbox.session_info(self._row_id, runtime=self._runtime)

    def serves(self, row: SessionRow) -> bool:
        """Whether ``row`` is still the running row this handle was built on, not one another create brought up."""
        return row.id == self._row_id and row.state == "running" and row.create_id == self._create_id

    def _held_runtime(self) -> ManagedSandboxSession:
        """The runtime session this worker holds; a reader's handle is refused."""
        if self._runtime is None:
            raise SandboxSessionNotHeldError(self._row_id)
        return self._runtime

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
        runtime = self._held_runtime()
        workdir = await self._workdir(runtime, cwd)
        task = asyncio.ensure_future(
            runtime.exec(
                argv,
                cwd=workdir,
                env=env,
                stdin=stdin,
                timeout_seconds=timeout_seconds,
                output_max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
            )
        )
        self._one_shots.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if task.cancelled() and (caller is None or caller.cancelling() == 0):
                # The cancel was the session's end (:meth:`kill_execs`), not the caller's own.
                raise SandboxError(f"sandbox session {self._row_id} ended while its exec ran") from None
            raise
        finally:
            self._one_shots.discard(task)

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        """Start ``argv`` interactively on the runtime session, its stream held to the exec output bound."""
        runtime = self._held_runtime()
        workdir = await self._workdir(runtime, cwd)
        inner = await runtime.exec_start(argv, cwd=workdir, env=env, timeout_seconds=timeout_seconds)
        handle = BoundedExecHandle(
            inner,
            max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
            on_killed=lambda: self._handles.discard(handle),
        )
        self._handles.add(handle)
        return handle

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
        """Hold one file verb, its path's walk and its runtime act, to the transfer timeout."""
        timeout = self._sandbox.sandbox_settings().file_transfer_timeout_seconds
        try:
            async with asyncio.timeout(timeout):
                yield
        except TimeoutError as exc:
            raise SandboxError(f"{verb} of {path!r} exceeded the {timeout}s transfer timeout") from exc

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        """Write ``data`` to the workspace ``path``; refused before it starts past the put-file bound.

        A path under a file is refused, and a put at a directory or at another kind than a regular file. With
        ``directory``, ``data`` that is no tar stream is refused before the runtime unpacks any of it, and a path
        at something that is not a directory is refused.
        """
        runtime = self._held_runtime()
        limit = self._sandbox.sandbox_settings().put_file_max_bytes
        if len(data) > limit:
            raise SandboxPutFileBoundError(len(data), limit)
        if directory:
            runtime.check_verb("put_directory")
        async with self._transfer_timeout(verb="put_file", path=path):
            walked = await self._walked(runtime, path)
            if directory:
                await asyncio.to_thread(check_tar_stream, data)
            if walked.existing_directory is None:
                raise SandboxRefusedError(f"path {path!r} lies under a file")
            if directory:
                if walked.entry is not None and walked.entry.kind != "directory":
                    raise _not_a_directory(path)
                await _named(runtime.put_directory(walked.path, data), path=path)
                return
            if walked.entry is not None:
                _check_regular_file(walked.entry, path)
            await _named(runtime.put_file(walked.path, data, existing_directory=walked.existing_directory), path=path)

    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        """Read the workspace ``path``; with ``directory``, the directory as a tar stream without the marker.

        A path where nothing is is a miss. Without ``directory`` a directory, or another kind than a regular file, is
        refused; with it, anything that is not a directory.
        """
        runtime = self._held_runtime()
        if directory:
            runtime.check_verb("get_directory")
        async with self._transfer_timeout(verb="get_file", path=path):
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

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the workspace directory ``path``, the platform's marker never among them.

        A path where nothing is is a miss; one at something that is not a directory is refused.
        """
        runtime = self._held_runtime()
        runtime.check_verb("list_dir")
        async with self._transfer_timeout(verb="list_dir", path=path):
            walked = await self._walked(runtime, path)
            if walked.entry is None:
                raise SandboxFileNotFoundError(path)
            if walked.entry.kind != "directory":
                raise _not_a_directory(path)
            entries = await _named(runtime.list_dir(walked.path), path=path)
        return entries_without_marker(entries, target=walked.path, root=runtime.workspace_path)

    async def touch(self) -> None:
        """Refresh ``expires_at`` in the row; a reader's handle is refused."""
        await self._sandbox.touch_session(self)

    async def destroy(self, *, remove_workspace: bool = True) -> None:
        """``destroy_session`` on this handle's id."""
        await self._sandbox.destroy_session(self._row_id, remove_workspace=remove_workspace)

    async def end(self) -> None:
        """End this handle's hold of the runtime session: every exec it started is killed and the runtime dropped."""
        self._runtime = None
        await self.kill_execs()

    async def kill_execs(self) -> None:
        """Kill every exec this handle started: its one-shot execs cancelled, then its interactive handles killed.

        A one-shot exec's caller then gets a :class:`SandboxError` naming the session's end. A
        cancellation of the caller while the one-shots end propagates before any interactive
        handle is killed, so those are left running; the failed kills of the handles are raised
        together.
        """
        one_shots, self._one_shots = self._one_shots, set()
        for task in one_shots:
            task.cancel()
        if one_shots:
            # The exec's outcome is its caller's, who awaits it; this wait only lets the cancel land.
            await asyncio.wait(one_shots)
        handles, self._handles = self._handles, set()
        errors: list[Exception] = []
        for handle in handles:
            try:
                await handle.kill()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise SandboxActsFailedError(f"killing the execs of sandbox session {self._row_id} failed", errors)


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
