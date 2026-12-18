"""A self-contained fake sandbox provider for the agents tests.

Built on the kit :class:`~tai42_kit.sandbox.ManagedSandbox` / :class:`~tai42_kit.sandbox.ManagedSandboxSession`
bases as a provider is: it implements the primitives of the kit's provider seam and a session subclass, so the
ledger, the verbs and the session-create chokepoint run the shipped kit. Each exec is a plain host subprocess over
the session's workspace, a host directory. The deep agent's
:class:`~tai42_agents.langchain_deep_agent.sandbox_backend.SandboxSessionBackend` derives ls/read/glob/grep/edit/write
from real ``sh``/``python3`` scripts run over ``exec``, so the fake must ACTUALLY execute — an in-memory stub could
not exercise those shell-derived file ops. It is permissive: it offers every network tier and isolation level and a
session's env, enforcing none of them, so a spec built from ``build_policied_spec`` always creates.

Deterministic and dependency-free: no docker, no real SDK, its ledger on an in-process Redis of its own. A persistent
key's workspace and home are directories that survive a reap; an ephemeral session's die with its compute.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import fakeredis
from tai42_contract.sandbox import (
    ExecResult,
    ProviderCapabilities,
    SandboxDisk,
    SandboxError,
    SandboxExecHandle,
    SandboxPolicy,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ExecDeadline,
    HostExecHandle,
    HostProcess,
    ListedCompute,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReachPolicy,
    ReadyEnvironment,
    SandboxDiskGoneError,
    SandboxDispatchSettings,
    run_host_process,
)
from tai42_kit.sandbox.host_files import read_host_file, stat_host_path, write_host_file
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.session import PathEntry

# A fixed PATH base so a spawned subprocess never inherits the host environment.
_BASE_PATH = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")

_CAPABILITIES = ProviderCapabilities(
    tiers=frozenset({"none", "internal", "egress"}),
    isolation=frozenset({"none", "container", "vm"}),
    create_env=True,
)


class FakeSandboxSession(ManagedSandboxSession):
    """One compute's runtime I/O as host subprocesses over its workspace directory."""

    def __init__(
        self,
        *,
        sandbox: FakeSandbox,
        session_id: str,
        workspace_path: str,
        home_path: str,
        private_dir_path: str,
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self._workspace_path = workspace_path
        self._home_path = home_path
        self._private_dir_path = private_dir_path
        self._handles: list[HostExecHandle] = []

    @property
    def workspace_path(self) -> str:
        return self._workspace_path

    @property
    def home_path(self) -> str:
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        return self._private_dir_path

    async def _spawn(self, argv: Sequence[str], *, cwd: str, stdin: bool) -> HostProcess:
        try:
            return await HostProcess.spawn(argv, cwd=cwd, env={"PATH": _BASE_PATH}, stdin=stdin)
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
        process = await self._spawn(argv, cwd=cwd, stdin=stdin is not None)
        return await run_host_process(
            process, stdin=stdin, timeout_seconds=timeout_seconds, output_max_bytes=max_output_bytes
        )

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float) -> SandboxExecHandle:
        deadline = ExecDeadline.from_now(timeout_seconds)
        handle = HostExecHandle(await self._spawn(argv, cwd=cwd, stdin=True), deadline=deadline)
        self._handles.append(handle)
        return handle

    async def _stat(self, path: str) -> PathEntry | None:
        return stat_host_path(path)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        await write_host_file(path, data)

    async def _get_file(self, path: str) -> bytes:
        return await read_host_file(path)

    async def end(self) -> None:
        """Kill every interactive exec this compute started."""
        for handle in self._handles:
            await handle.kill()


class FakeSandbox(ManagedSandbox):
    """Subprocess-backed fake provider for the agents tests.

    A persistent key's workspace and home are directories under a temp root, kept until their removal; every
    compute is a directory of its own holding its private directory and, for an ephemeral session, its workspace
    and home, removed with the compute.
    """

    def __init__(self) -> None:
        self._ledger_server = fakeredis.FakeServer()
        super().__init__(ledger_client=self._ledger_client)
        self._root = tempfile.mkdtemp(prefix="tai-agents-fake-sbx-")
        # The dispatch knobs a test overrides (e.g. the default short-exec timeout).
        self.dispatch = SandboxDispatchSettings()
        # The instant the clock reads instead of now, while a reap is driven.
        self._clock: datetime | None = None
        self._computes: dict[str, ListedCompute] = {}
        self._sessions: dict[str, FakeSandboxSession] = {}

    @contextlib.asynccontextmanager
    async def _ledger_client(self) -> AsyncIterator[fakeredis.FakeAsyncRedis]:
        client = fakeredis.FakeAsyncRedis(server=self._ledger_server, decode_responses=True)
        try:
            yield client
        finally:
            await client.aclose()

    def _now(self) -> datetime:
        return self._clock if self._clock is not None else datetime.now(UTC)

    def dispatch_settings(self) -> SandboxDispatchSettings:
        """The settable dispatch knobs."""
        return self.dispatch

    async def capabilities(self) -> ProviderCapabilities:
        return _CAPABILITIES

    def _disk(self, workspace_key: str, disk: SandboxDisk) -> Path:
        return Path(self._root, f"{disk}s", workspace_key)

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return self._disk(workspace_key, disk).is_dir()

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk) -> bool:
        self._disk(workspace_key, disk).mkdir(parents=True, exist_ok=True)
        return True

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(self._disk(workspace_key, disk))

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        key = row.workspace_key
        leftovers = [compute for compute in self._computes.values() if compute.workspace_key == key]
        if leftovers:
            await renew()
        for leftover in leftovers:
            await self._destroy_compute(leftover.provider_ref)
        compute_id = uuid.uuid4().hex
        directory = Path(self._root, "computes", compute_id)
        if spec.durability == "persistent":
            workspace, home = self._disk(key, "workspace"), self._disk(key, "home")
            if not workspace.is_dir():
                raise SandboxDiskGoneError("workspace")
            if not home.is_dir():
                raise SandboxDiskGoneError("home")
        else:
            workspace, home = directory / "workspace", directory / "home"
        for made in (workspace, home, directory / "private"):
            made.mkdir(parents=True, exist_ok=True)
        ref: ProviderRef = {"id": compute_id}
        self._computes[compute_id] = ListedCompute(
            workspace_key=key, durability=spec.durability, row_id=row.id, provider_ref=ref
        )
        self._sessions[compute_id] = FakeSandboxSession(
            sandbox=self,
            session_id=compute_id,
            workspace_path=os.path.realpath(workspace),
            home_path=os.path.realpath(home),
            private_dir_path=os.path.realpath(directory / "private"),
        )
        return ref

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        return self._sessions[str(provider_ref["id"])]

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        compute_id = str(provider_ref["id"])
        if self._computes.pop(compute_id, None) is None:
            return False
        await self._sessions.pop(compute_id).end()
        shutil.rmtree(Path(self._root, "computes", compute_id))
        return True

    async def _list_objects(self) -> list[ProviderObject]:
        return list(self._computes.values())

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        return []

    async def destroy_session_via_reap(self, session_id: str) -> None:
        """Reap the session as its TTL passed: a persistent workspace survives, an ephemeral one dies."""
        row = await self.read_session(session_id)
        self._clock = row.expires_at_datetime()
        try:
            await self.reap()
        finally:
            self._clock = None

    def dispose(self) -> None:
        """Remove the whole temp root — the fixture teardown hook."""
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(self._root)


def permissive_sandbox_policy() -> SandboxPolicy:
    """The wide-open policy the fake binds so only a provider inability, never the
    chokepoint, could reject a spec: egress open, no isolation floor, persistent
    allowed, transcript scrub off."""
    return SandboxPolicy(egress="egress", isolation="none", scrub_transcript=False, durable=True)


def make_fake_sandbox() -> FakeSandbox:
    """A bound, ready-to-create fake provider (its policy already installed)."""
    sandbox = FakeSandbox()
    sandbox.bind_policy(permissive_sandbox_policy())
    return sandbox
