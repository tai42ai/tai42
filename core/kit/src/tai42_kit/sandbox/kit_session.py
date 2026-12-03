"""The kit session — the ledger-backed handle every consumer receives, on every provider.

It owns every verb on a session and holds, for every provider, the exec output bound, the
put-file bound, the containment of every file verb's ``path`` in the workspace — the platform's
marker in no listing and no directory get, and a put or a get at its path refused —, the
transfer timeout and the tracking of every exec it started; it delegates each runtime act to the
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
from collections.abc import Awaitable, Sequence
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
    SandboxPathOutsideWorkspaceError,
    SandboxPlatformPathError,
    SandboxPolicy,
    SandboxPutFileBoundError,
    SandboxSession,
    SandboxSessionInfo,
    SandboxSessionNotHeldError,
)

from tai42_kit.sandbox.exec_bounds import BoundedExecHandle
from tai42_kit.sandbox.session_marker import check_not_marker
from tai42_kit.sandbox.tar_stream import check_tar_stream
from tai42_kit.sandbox.workspace_paths import resolve_workspace_path

if TYPE_CHECKING:
    from tai42_kit.sandbox.base import ManagedSandbox
    from tai42_kit.sandbox.ledger import SessionRow
    from tai42_kit.sandbox.session import ManagedSandboxSession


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
        task = asyncio.ensure_future(
            runtime.exec(
                argv,
                cwd=cwd,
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
        inner = await runtime.exec_start(argv, cwd=cwd, env=env, timeout_seconds=timeout_seconds)
        handle = BoundedExecHandle(
            inner,
            max_bytes=self._sandbox.sandbox_settings().exec_output_max_bytes,
            on_killed=lambda: self._handles.discard(handle),
        )
        self._handles.add(handle)
        return handle

    def _contained(self, runtime: ManagedSandboxSession, path: str) -> str:
        target = resolve_workspace_path(path, root=runtime.workspace_path, contain_absolute=True)
        check_not_marker(target, root=runtime.workspace_path, path=path)
        return target

    async def _transfer[T](self, work: Awaitable[T], *, verb: str, path: str) -> T:
        """Run one runtime transfer under the transfer timeout; its path refusals name the caller's own ``path``."""
        timeout = self._sandbox.sandbox_settings().file_transfer_timeout_seconds
        try:
            return await asyncio.wait_for(work, timeout)
        except TimeoutError as exc:
            raise SandboxError(f"{verb} of {path!r} exceeded the {timeout}s transfer timeout") from exc
        except SandboxFileNotFoundError as missing:
            raise SandboxFileNotFoundError(path) from missing
        except SandboxIsADirectoryError as a_directory:
            raise SandboxIsADirectoryError(path) from a_directory
        except SandboxPathOutsideWorkspaceError as escape:
            raise SandboxPathOutsideWorkspaceError(path, escape.root) from escape
        except SandboxPlatformPathError as platform_s:
            raise SandboxPlatformPathError(path) from platform_s

    async def put_file(self, path: str, data: bytes, *, directory: bool = False) -> None:
        """Write ``data`` to the contained workspace ``path``; refused before it starts past the put-file bound.

        With ``directory``, ``data`` that is no tar stream is refused before the runtime unpacks any of it.
        """
        runtime = self._held_runtime()
        limit = self._sandbox.sandbox_settings().put_file_max_bytes
        if len(data) > limit:
            raise SandboxPutFileBoundError(len(data), limit)
        target = self._contained(runtime, path)
        if directory:
            await asyncio.to_thread(check_tar_stream, data)
        work = runtime.put_directory(target, data) if directory else runtime.put_file(target, data)
        await self._transfer(work, verb="put_file", path=path)

    async def get_file(self, path: str, *, directory: bool = False) -> bytes:
        """Read the contained workspace ``path``; with ``directory``, the directory as a tar stream."""
        runtime = self._held_runtime()
        target = self._contained(runtime, path)
        work = runtime.get_directory(target) if directory else runtime.get_file(target)
        return await self._transfer(work, verb="get_file", path=path)

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        """The entries of the contained workspace directory ``path``, the platform's marker never among them."""
        runtime = self._held_runtime()
        target = self._contained(runtime, path)
        return await self._transfer(runtime.list_dir(target), verb="list_dir", path=path)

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
