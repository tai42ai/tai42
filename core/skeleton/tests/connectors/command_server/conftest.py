"""The command server's fixtures: the in-memory sandbox provider registered on a bound app."""

from __future__ import annotations

import asyncio
import os
import posixpath
import tempfile
from collections.abc import AsyncIterator, Collection, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import ExecResult, SandboxDirEntry, SandboxExecHandle, SandboxPolicy
from tai42_contract.sandbox_profiles import SandboxProfile
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import HostExecHandle, HostProcess, ProviderRef
from tai42_kit.sandbox.exec_channels import base_env_path, unwrap_exec, wrap_exec
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app import instance
from tai42_skeleton.app.instance import build_app
from tai42_skeleton.connectors.command_server import call_meta
from tai42_skeleton.operations.limits import effective
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.ownership import check
from tai42_skeleton.sandbox_profiles import resolve
from tai42_skeleton.sessions import network_tier

from ..._fakes.ownership_check import set_ownership_gate
from ..._fakes.person_limits import MemoryPersonLimits, install_person_limits
from ...sandbox.in_memory_provider import InMemorySandbox, InMemorySession


class RecordingSession(InMemorySession):
    """The in-memory session that also lists a directory and answers ``mkdir``, ``rm``, ``mv`` and ``prepare``.

    It records the commands it ran and the files written.

    ``prepare <name> <text>`` writes the file ``name`` in the directory it runs in.

    An interactive exec is a process of this host, its directory recorded in ``started_in`` and its command
    in ``started_with``; it ends with the compute.
    """

    ran: list[list[str]]
    written: list[str]
    started_in: list[str]
    started_with: list[list[str]]
    execs: list[HostExecHandle]
    processes: list[HostProcess]
    _cwd: str
    mkdir_result = ExecResult(exit_code=0, stdout="", stderr="")
    rm_result = ExecResult(exit_code=0, stdout="", stderr="")

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.ran = []
        self.written = []
        self.started_in = []
        self.started_with = []
        self.execs = []
        self.processes = []

    def _run(self, cmd: list[str], stdin: bytes) -> ExecResult:
        self.ran.append(cmd)
        if cmd[0] == "mkdir":
            return self.mkdir_result
        if cmd[0] == "rm":
            removed = self._at(cmd[-1])
            for path in [path for path in self.files if path.startswith(f"{removed}/")]:
                del self.files[path]
            return self.rm_result
        if cmd[0] == "mv":
            return self._rename(*map(self._at, cmd[-2:]))
        if cmd[0] == "prepare":
            self.files[self._at(cmd[1])] = cmd[2].encode()
            return ExecResult(exit_code=0, stdout="", stderr="")
        if cmd[0] == "refuse":
            return ExecResult(exit_code=2, stdout="", stderr=f"{cmd[1]}\n")
        return super()._run(cmd, stdin)

    def _at(self, path: str) -> str:
        """The workspace's path a command names by ``path`` from the directory it runs in."""
        return posixpath.normpath(posixpath.join(self._cwd, path))

    def _rename(self, source: str, target: str) -> ExecResult:
        """``mv -T`` of a directory: refused onto one that holds a file."""
        if any(path.startswith(f"{target}/") for path in self.files):
            return ExecResult(exit_code=1, stdout="", stderr=f"mv: cannot overwrite '{target}': Directory not empty\n")
        for path in [path for path in self.files if path.startswith(f"{source}/")]:
            self.files[f"{target}{path.removeprefix(source)}"] = self.files.pop(path)
        return ExecResult(exit_code=0, stdout="", stderr="")

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
        inside = [held.removeprefix(f"{path}/") for held in self.files if held.startswith(f"{path}/")]
        return [
            SandboxDirEntry(
                name=name,
                kind="file" if name in inside else "dir",
                bytes=0,
                modified_at=datetime(2030, 1, 1, tzinfo=UTC),
            )
            for name in sorted({held.split("/", 1)[0] for held in inside})
        ]

    async def _exec(self, argv: Sequence[str], *, cwd: str, **kwargs: Any) -> ExecResult:
        self._cwd = cwd
        return await super()._exec(argv, cwd=cwd, **kwargs)

    async def _put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        self.written.append(path)
        await super()._put_file(path, data, existing_directory=existing_directory)

    def _host_directory(self, cwd: str) -> Path:
        """The host's directory an interactive exec in ``cwd`` runs in, a new empty one."""
        return Path(tempfile.mkdtemp())

    def _host_env(self) -> dict[str, str]:
        """The host's environment an interactive exec starts from."""
        return {"PATH": os.environ["PATH"]}

    def _host_argv(self, argv: Sequence[str], cwd: str, host_directory: Path) -> list[str]:
        """``argv`` as the host runs it in ``host_directory``, which stands there for ``cwd``."""
        return list(argv)

    async def _exec_start(self, argv: Sequence[str], *, cwd: str, timeout_seconds: float | None) -> SandboxExecHandle:
        assert timeout_seconds is None
        wrapped = unwrap_exec(argv)
        assert wrapped is not None
        host_directory = self._host_directory(cwd)
        env_file = host_directory / "env"
        env_file.write_bytes(self.private_files[base_env_path(self.private_dir_path)])
        process = await HostProcess.spawn(
            wrap_exec(
                self._host_argv(wrapped.argv, cwd, host_directory),
                env_file=str(env_file),
                block_length=wrapped.block_length,
            ),
            cwd=str(host_directory),
            env=self._host_env(),
            stdin=True,
        )
        self.started_in.append(cwd)
        self.started_with.append(list(wrapped.argv))
        self.processes.append(process)
        self.execs.append(HostExecHandle(process, deadline=None))
        return self.execs[-1]


def profile_of(name: str, **fields: Any) -> SandboxProfile:
    """The profile ``name``, carol's unless ``fields`` say otherwise."""
    now = datetime(2030, 1, 1, tzinfo=UTC)
    return SandboxProfile.model_validate(
        {"name": name, "owner": "carol", "idle_seconds": 1800, "created_at": now, "updated_at": now, **fields}
    )


@dataclass
class Deployment:
    """What stands beside the sandbox: the profiles, their reads by name, and the per-person overrides.

    ``default`` is the deployment's and everyone's; ``small`` and ``off``, which is disabled, are carol's.
    """

    limits: MemoryPersonLimits
    profile_reads: list[str] = field(default_factory=list)
    profiles: dict[str, SandboxProfile] = field(
        default_factory=lambda: {
            "default": profile_of("default", owner="deployment", visibility="shared", shared_with="*"),
            "small": profile_of(
                "small", network="internal", cpu=0.5, memory_mb=256, disk_class="fast", idle_seconds=60
            ),
            "off": profile_of("off", enabled=False),
        }
    )


class CommandSandbox(InMemorySandbox):
    """The in-memory provider over :class:`RecordingSession`, isolating as ``isolation`` says."""

    session_cls = RecordingSession

    def runtime_of(self, workspace_key: str) -> RecordingSession:
        """The runtime session of the key's newest compute."""
        found = [session for session in self.sessions.values() if session.workspace_key == workspace_key]
        assert isinstance(found[-1], RecordingSession)
        return found[-1]

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        runtime = self.sessions[str(provider_ref["id"])]
        assert isinstance(runtime, RecordingSession)
        for handle in runtime.execs:
            await handle.kill()
        return await super()._destroy_compute(provider_ref)

    isolation: Sequence[str] = ("container",)

    async def capabilities(self):
        return (await super().capabilities()).model_copy(update={"isolation": frozenset(self.isolation)})


@pytest.fixture
def no_provider(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A bound app with no sandbox provider."""
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", None)
        yield


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch, ledger_redis: object, open_reach: None) -> Iterator[CommandSandbox]:
    """A bound app whose sandbox provider is the in-memory one."""
    sandbox = CommandSandbox()
    sandbox.bind_policy(SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True))
    app = build_app()
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", sandbox)
        yield sandbox


@pytest.fixture
def command_image(monkeypatch: pytest.MonkeyPatch) -> str:
    """``CONNECTORS_COMMAND_IMAGE`` set for the test."""
    image = "registry.test/mcp@sha256:" + "a" * 64
    monkeypatch.setenv("CONNECTORS_COMMAND_IMAGE", image)
    reset_all_settings()
    return image


@pytest.fixture
async def deployment(
    monkeypatch: pytest.MonkeyPatch, provider: CommandSandbox, command_image: str
) -> AsyncIterator[Deployment]:
    """A deployment with the command image set, its app serving on the test's loop over ``provider``."""
    loop = asyncio.get_running_loop()
    app = SimpleNamespace(serving_loop=lambda: loop, sandboxes=tai42_app.sandboxes)
    monkeypatch.setattr(instance, "_app", app)
    standing = Deployment(limits=install_person_limits(monkeypatch, MemoryPersonLimits()))

    async def read_profile(name: str) -> SandboxProfile | None:
        standing.profile_reads.append(name)
        return standing.profiles.get(name)

    async def readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"sandbox", "variables"}

    async def person_of(principal: str) -> Person:
        return Person(key=principal, principal_ids=(principal,))

    async def display_name(principal: str) -> str:
        return principal.capitalize()

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setattr(resolve, "read_profile", read_profile)
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
    monkeypatch.setattr(effective, "person_of_principal", person_of)
    for module in (network_tier, call_meta):
        monkeypatch.setattr(module, "principal_display_name", display_name)
    yield standing
    await release_loop_bound_resources()
