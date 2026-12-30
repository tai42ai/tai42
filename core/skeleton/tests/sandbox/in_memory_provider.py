"""An in-memory sandbox provider over the shipped kit base.

Its runtime session interprets a few argv: ``cat`` echoes stdin, ``write <name> <text>`` and
``read <name>`` move a workspace file, ``loud <n>`` prints ``n`` bytes. A persistent key's files
outlive its sessions until its disks are removed; an ephemeral session's die with it. The marker
commands of a persistent session's two disks are run over both its file maps, and the write of the
base-env file into ``private_files``. An exec's command is read out of the kit's wrapper, its environment
block cut off its stdin.
"""

from __future__ import annotations

import posixpath
from collections.abc import Sequence
from typing import ClassVar

from tai42_contract.sandbox import (
    SANDBOX_DISKS,
    ExecResult,
    ProviderCapabilities,
    SandboxDisk,
    SandboxError,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import (
    ClaimRenewal,
    ListedCompute,
    ManagedSandbox,
    ManagedSandboxSession,
    ProviderObject,
    ProviderRef,
    ReadyEnvironment,
    SandboxDiskGoneError,
    SandboxDispatchSettings,
)
from tai42_kit.sandbox.disk_marker import disk_marker_paths, marker_read_command, marker_write_command
from tai42_kit.sandbox.exec_channels import ENV_BLOCK_END, base_env_path, base_env_write_command, unwrap_exec
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.sandbox.network import ReachPolicy
from tai42_kit.sandbox.session import PathEntry


class InMemorySession(ManagedSandboxSession):
    """A runtime session whose workspace and home are in-memory file maps.

    ``files`` maps the workspace's paths; ``home`` the home's, relative to its mount; ``private_files`` the compute's
    private directory's.
    """

    def __init__(
        self,
        *,
        sandbox: ManagedSandbox,
        session_id: str,
        workspace_key: str,
        home_path: str,
        files: dict[str, bytes],
        home: dict[str, bytes],
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self.workspace_key = workspace_key
        self.files = files
        self.home = home
        self.private_files: dict[str, bytes] = {}
        self.ended = False
        self._home_path = home_path

    @property
    def workspace_path(self) -> str:
        return f"/ws/{self.workspace_key}"

    @property
    def home_path(self) -> str:
        return self._home_path

    @property
    def private_dir_path(self) -> str:
        return "/private"

    async def _exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        stdin: bytes | None = None,
        timeout_seconds: float,
        max_output_bytes: int,
    ) -> ExecResult:
        if self.ended:
            raise SandboxError("no compute of this session stands")
        marked = self._run_marker_command(list(argv))
        if marked is not None:
            return marked
        env_file = base_env_path(self.private_dir_path)
        if list(argv) == base_env_write_command(env_file):
            self.private_files[env_file] = stdin or b""
            return ExecResult(exit_code=0, stdout="", stderr="")
        wrapped = unwrap_exec(argv)
        assert wrapped is not None, f"an exec ran outside the kit's wrapper: {argv}"
        assert wrapped.env_file in self.private_files, "the compute holds no base environment"
        stdin = stdin or b""
        if wrapped.block_length:
            stdin = stdin[wrapped.block_length + len(ENV_BLOCK_END) :]
        result = self._run(wrapped.argv, stdin)
        dropped = len(result.stdout.encode()) - max_output_bytes
        if dropped <= 0:
            return result
        # Held to the bound as a killed exec is: the first bytes kept, the rest counted dropped.
        kept = result.stdout.encode()[:max_output_bytes].decode(errors="ignore")
        return result.model_copy(update={"stdout": kept, "output_truncated": True, "output_bytes_dropped": dropped})

    def _run_marker_command(self, cmd: list[str]) -> ExecResult | None:
        """The result of a disk marker command over this session's two disks; ``None`` for any other."""
        paths = disk_marker_paths(workspace_path=self.workspace_path, home_path=self.home_path)
        disks = ((self.files, paths[0]), (self.home, posixpath.relpath(paths[1], self.home_path)))
        if cmd == marker_write_command(self.workspace_key, paths):
            for disk, path in disks:
                disk[path] = f"{self.workspace_key}\n".encode()
            return ExecResult(exit_code=0, stdout="", stderr="")
        if cmd == marker_read_command(paths):
            lines = [disk.get(path, b"").decode().split("\n", 1)[0] for disk, path in disks]
            return ExecResult(exit_code=0, stdout="".join(f"{line}\n" for line in lines), stderr="")
        return None

    def _run(self, cmd: list[str], stdin: bytes) -> ExecResult:
        if cmd[0] == "cat":
            return ExecResult(exit_code=0, stdout=stdin.decode(), stderr="")
        if cmd[0] == "write":
            self.files[cmd[1]] = cmd[2].encode()
            return ExecResult(exit_code=0, stdout="", stderr="")
        if cmd[0] == "read":
            if cmd[1] not in self.files:
                return ExecResult(exit_code=1, stdout="", stderr="absent")
            return ExecResult(exit_code=0, stdout=self.files[cmd[1]].decode(), stderr="")
        if cmd[0] == "loud":
            return ExecResult(exit_code=0, stdout="x" * int(cmd[1]), stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        raise NotImplementedError

    async def _stat(self, path: str) -> PathEntry | None:
        if path in self.files:
            return PathEntry("file", None)
        if any(name.startswith(f"{path}/") for name in self.files):
            return PathEntry("directory", None)
        return None

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        self.files[path] = data

    async def _get_file(self, path: str) -> bytes:
        if path not in self.files:
            if any(name.startswith(f"{path.rstrip('/')}/") for name in self.files):
                raise SandboxIsADirectoryError(path)
            raise SandboxFileNotFoundError(path)
        return self.files[path]


class InMemorySandbox(ManagedSandbox):
    """The in-memory provider, every facet but the caps, a create's env and an environment offered.

    A session's compute is its entry in ``objects``, by the id its ref names, and its runtime session
    its entry in ``sessions``. A persistent key's disks are its file maps in ``disks`` and ``homes``.
    ``created_keys``, ``destroyed`` and ``removed`` record what the provider was asked: the workspace
    key of each compute made, of each destroy of a compute that succeeded, and of each disk removed.
    """

    session_cls: ClassVar[type[InMemorySession]] = InMemorySession

    def __init__(self) -> None:
        super().__init__()
        self.created_keys: list[str] = []
        self.destroyed: list[str] = []
        self.removed: list[str] = []
        self.disks: dict[str, dict[str, bytes]] = {}
        self.homes: dict[str, dict[str, bytes]] = {}
        self.objects: dict[str, ListedCompute] = {}
        self.sessions: dict[str, InMemorySession] = {}
        self.applied_reaches: list[ReachPolicy] = []

    def dispatch_settings(self) -> SandboxDispatchSettings:
        return SandboxDispatchSettings()

    async def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            tiers=frozenset({"none", "internal", "egress"}), isolation=frozenset({"none", "container", "vm"})
        )

    def _disk_maps(self, disk: SandboxDisk) -> dict[str, dict[str, bytes]]:
        """The file maps of every key's ``disk``."""
        return self.disks if disk == "workspace" else self.homes

    async def _disk_stands(self, workspace_key: str, disk: SandboxDisk) -> bool:
        return workspace_key in self._disk_maps(disk)

    async def _make_disk(self, workspace_key: str, disk: SandboxDisk, spec: SandboxSessionSpec) -> bool:
        self._disk_maps(disk)[workspace_key] = {}
        return True

    async def _create_compute(
        self,
        row: SessionRow,
        spec: SandboxSessionSpec,
        way_host_addresses: Sequence[str],
        environment: ReadyEnvironment | None,
        renew: ClaimRenewal,
    ) -> ProviderRef:
        key = row.workspace_key
        files: dict[str, bytes] = {}
        home: dict[str, bytes] = {}
        if spec.durability == "persistent":
            for disk in SANDBOX_DISKS:
                if key not in self._disk_maps(disk):
                    raise SandboxDiskGoneError(disk)
            files, home = self.disks[key], self.homes[key]
        compute_id = f"compute-{len(self.created_keys) + 1}"
        self.created_keys.append(key)
        ref: ProviderRef = {"id": compute_id}
        self.objects[compute_id] = ListedCompute(
            workspace_key=key, durability=spec.durability, row_id=row.id, provider_ref=ref
        )
        self.sessions[compute_id] = self.session_cls(
            sandbox=self, session_id=compute_id, workspace_key=key, home_path=spec.home_path, files=files, home=home
        )
        return ref

    async def _session(self, provider_ref: ProviderRef, row: SessionRow) -> ManagedSandboxSession:
        return self.sessions[str(provider_ref["id"])]

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        compute_id = str(provider_ref["id"])
        ended = self.objects.pop(compute_id, None)
        runtime = self.sessions[compute_id]
        runtime.ended = True
        self.destroyed.append(runtime.workspace_key)
        return ended is not None

    async def _remove_disk(self, workspace_key: str, disk: SandboxDisk) -> None:
        self.removed.append(workspace_key)
        self._disk_maps(disk).pop(workspace_key, None)

    async def _list_objects(self) -> list[ProviderObject]:
        return list(self.objects.values())

    async def _apply_reach_policy(self, reach: ReachPolicy) -> list[str]:
        self.applied_reaches.append(reach)
        return []
