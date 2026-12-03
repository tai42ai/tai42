"""The host-subprocess session.

``LocalSandboxSession`` implements only the runtime I/O the contract asks of a
:class:`~tai42_contract.sandbox.SandboxSession` — ``workspace_path``, ``stat_path``, ``exec``,
``exec_start``, ``put_file``, ``get_file`` — over a plain host subprocess (a
:class:`~tai42_kit.sandbox.HostProcess`, its interactive exec a
:class:`~tai42_kit.sandbox.HostExecHandle`) and the host filesystem; the ledger/TTL
bookkeeping (``id`` / ``info`` / ``touch`` / ``destroy``) is inherited from
:class:`~tai42_kit.sandbox.ManagedSandboxSession`.

SECURITY INVARIANTS held here:

- CLEAN env — a subprocess is spawned with a fixed ``PATH`` base plus the session's
  ``spec.env`` and any per-exec ``env`` overlay, NEVER the host ``os.environ``. A
  ``SecretStr`` value is unwrapped ONLY at the spawn call, never into a repr/log/error.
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

from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxDurability,
    SandboxError,
    SandboxExecHandle,
)
from tai42_kit.sandbox import ExecDeadline, HostExecHandle, HostProcess, ManagedSandboxSession, run_host_process
from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.session import PathEntry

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
        durability: SandboxDurability,
        base_path: str,
        spec_env: dict[str, SecretStr],
        sidecar_path: str | None,
    ) -> None:
        """Bind the session to its realpath-resolved ``workspace_path``, base env and sidecar."""
        super().__init__(sandbox=sandbox, session_id=session_id)
        # The ABSOLUTE, realpath-resolved workspace root.
        self._workspace_path = workspace_path
        self._durability: SandboxDurability = durability
        self._base_path = base_path
        self._spec_env = dict(spec_env)
        self._sidecar_path = sidecar_path
        self._handles: list[HostExecHandle] = []

    @property
    def workspace_path(self) -> str:
        """The absolute, realpath-resolved workspace root on the host filesystem."""
        return self._workspace_path

    @property
    def durability(self) -> SandboxDurability:
        """This session's durability (``ephemeral`` or ``persistent``)."""
        return self._durability

    @property
    def sidecar_path(self) -> str | None:
        """The sidecar file of a persistent workspace disk, removed with it; ``None`` for an ephemeral session."""
        return self._sidecar_path

    # -- env ----------------------------------------------------------------------

    def _build_env(self, env: dict[str, SecretStr] | None) -> dict[str, str]:
        """The CLEAN subprocess env: the fixed ``PATH`` base, overlaid by ``spec.env`` then per-exec ``env``.

        Per-exec keys win, a supplied ``PATH`` wins over the base. SecretStr values are
        unwrapped ONLY here, never logged.
        """
        merged: dict[str, str] = {"PATH": self._base_path}
        for key, value in self._spec_env.items():
            merged[key] = value.get_secret_value()
        if env:
            for key, value in env.items():
                merged[key] = value.get_secret_value()
        return merged

    # -- exec ---------------------------------------------------------------------

    async def _spawn(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, str],
        stdin: bool,
    ) -> HostProcess:
        """Spawn a host subprocess in its own session/process-group, anchored by the kit.

        The anchor lets a later kill reach what the command leaves in its group. A spawn
        failure (a missing binary, an unwritable cwd, an env the host cannot hold) raises a
        typed error NAMING the binary, never any env value.
        """
        if not argv:
            raise SandboxError("sandbox exec requires a non-empty argv")
        try:
            return await HostProcess.spawn(argv, cwd=cwd, env=env, stdin=stdin)
        except (OSError, ValueError) as exc:
            raise SandboxError(f"sandbox exec could not spawn {argv[0]!r}: {exc}") from exc

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        stdin: bytes | None = None,
        timeout_seconds: float,
        output_max_bytes: int,
    ) -> ExecResult:
        """Run ``argv`` to completion and return its :class:`ExecResult`.

        A host-side timeout kills the process and raises :class:`SandboxExecTimeoutError`; output past
        ``output_max_bytes`` kills it and returns its result kept to the bound, marked truncated; any
        other failure (a failed stdin write, a cancelled call) kills it and propagates.
        """
        process = await self._spawn(
            argv,
            cwd=cwd,
            env=self._build_env(env),
            stdin=stdin is not None,
        )
        return await run_host_process(
            process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=output_max_bytes
        )

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        """Start ``argv`` as a live interactive subprocess and return its :class:`SandboxExecHandle`.

        The exec's ``timeout_seconds`` deadline is fixed as it is spawned, so the handle's output
        is bounded by what is left of it whenever the caller first reads.
        """
        deadline = ExecDeadline.from_now(timeout_seconds)
        process = await self._spawn(
            argv,
            cwd=cwd,
            env=self._build_env(env),
            stdin=True,
        )
        handle = HostExecHandle(process, deadline=deadline)
        self._handles.append(handle)
        return handle

    # -- file transfer ------------------------------------------------------------

    async def stat_path(self, path: str) -> PathEntry | None:
        """What is at the host ``path``, its last component not followed."""
        return stat_host_path(path)

    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        """Write ``data`` to the regular file at the resolved host ``path``, its missing directories made."""
        await write_host_file(path, data)

    async def get_file(self, path: str) -> bytes:
        """Read the regular file at the resolved host ``path``."""
        return await read_host_file(path)

    # -- teardown -----------------------------------------------------------------

    async def terminate_handles(self) -> None:
        """Kill every interactive subprocess this session started, and whatever each left running in its process group.

        Idempotent on an already-killed handle. Called by the provider teardown primitive.
        """
        for handle in self._handles:
            await handle.kill()
