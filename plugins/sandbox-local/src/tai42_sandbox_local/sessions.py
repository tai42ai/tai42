"""The host-subprocess session.

``LocalSandboxSession`` implements the kit's runtime primitives over a plain host subprocess (a
:class:`~tai42_kit.sandbox.HostProcess`, its interactive exec a
:class:`~tai42_kit.sandbox.HostExecHandle`) and the host filesystem.

SECURITY INVARIANTS held here:

- CLEAN env — a subprocess is spawned with the provider's ``PATH`` alone, NEVER the host
  ``os.environ``; what else a command runs under is the kit's, through the exec's own channels.
- HOST I/O AT THE KIT'S PATH — the session answers what is at a host path, every link
  answered with its own target, and performs real host I/O at the path the kit resolved;
  the containment of every path and relative ``cwd`` is the kit's.
- LOUD failure — every host error surfaces as a typed
  :class:`~tai42_contract.sandbox.SandboxError`; the only swallowed case is the
  contract's idempotent no-op on destroy (an already-gone directory). A kill reaches a
  process group only while the kit's anchor holds it (:class:`~tai42_kit.sandbox.HostProcess`),
  so a released group is never signalled and a kill is never a shot at a reused id.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from tai42_contract.sandbox import (
    ExecResult,
    SandboxError,
    SandboxExecHandle,
)
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, ManagedSandboxSession, run_host_process
from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.session import PathEntry

from tai42_sandbox_local.execs import ComputeExecs

if TYPE_CHECKING:
    from tai42_sandbox_local.provider import LocalSandbox


class LocalSandboxSession(ManagedSandboxSession):
    """One host-subprocess session over a workspace directory on the host filesystem.

    Its ``id`` is its compute directory: its record, and an ephemeral session's scratch workspace inside.
    """

    def __init__(
        self,
        *,
        sandbox: LocalSandbox,
        session_id: str,
        workspace_path: str,
        home_path: str,
        base_path: str,
        execs: ComputeExecs,
    ) -> None:
        """Bind the session to its realpath-resolved ``workspace_path`` and this worker's ``execs`` in it.

        Every exec is spawned with ``base_path`` as its ``PATH``.
        """
        super().__init__(sandbox=sandbox, session_id=session_id)
        # The ABSOLUTE, realpath-resolved workspace root.
        self._workspace_path = workspace_path
        self._home_path = home_path
        self._env = {"PATH": base_path}
        self._execs = execs

    @property
    def workspace_path(self) -> str:
        """The absolute, realpath-resolved workspace root on the host filesystem."""
        return self._workspace_path

    @property
    def home_path(self) -> str:
        """The home path the session's row names."""
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        """The compute directory."""
        return self.id

    # -- exec ---------------------------------------------------------------------

    async def _spawn(self, argv: Sequence[str], *, cwd: str, stdin: bool) -> HostProcess:
        """Spawn a host subprocess in its own session/process-group, anchored by the kit.

        The anchor lets a later kill reach what the command leaves in its group. A spawn
        failure (a missing binary, an unwritable cwd) raises a typed error NAMING the binary.
        """
        try:
            return await HostProcess.spawn(argv, cwd=cwd, env=self._env, stdin=stdin)
        except (OSError, ValueError) as exc:
            raise SandboxError(f"sandbox exec could not spawn {argv[0]!r}: {exc}") from exc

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

    # -- file transfer ------------------------------------------------------------

    async def _stat(self, path: str) -> PathEntry | None:
        """What is at the host ``path``, its last component not followed."""
        return stat_host_path(path)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        """Write ``data`` to the regular file at the resolved host ``path``, its missing directories made."""
        await write_host_file(path, data)

    async def _get_file(self, path: str) -> bytes:
        """Read the regular file at the resolved host ``path``."""
        return await read_host_file(path)
