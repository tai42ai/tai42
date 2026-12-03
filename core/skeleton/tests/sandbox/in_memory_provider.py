"""An in-memory sandbox provider over the shipped kit base, with its ledger on an in-process Redis.

Its runtime session interprets a few argv: ``cat`` echoes stdin, ``write <name> <text>`` and
``read <name>`` move a workspace file, ``loud <n>`` prints ``n`` bytes. A persistent key's files
outlive its sessions until its disks are removed; an ephemeral session's die with it.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence
from typing import Any

import fakeredis
import pytest
from pydantic import SecretStr
from tai42_contract.sandbox import (
    ExecResult,
    SandboxExecHandle,
    SandboxFileNotFoundError,
    SandboxIsADirectoryError,
    SandboxSessionSpec,
)
from tai42_kit.sandbox import LabelledObject, ManagedSandbox, ManagedSandboxSession, SandboxDispatchSettings
from tai42_kit.sandbox.session import PathEntry


class InMemorySession(ManagedSandboxSession):
    """A runtime session whose workspace is an in-memory file map."""

    def __init__(
        self, *, sandbox: ManagedSandbox, session_id: str, workspace_key: str, files: dict[str, bytes]
    ) -> None:
        super().__init__(sandbox=sandbox, session_id=session_id)
        self.workspace_key = workspace_key
        self.files = files

    @property
    def workspace_path(self) -> str:
        return f"/ws/{self.workspace_key}"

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
        result = self._run(list(argv), stdin)
        dropped = len(result.stdout.encode()) - output_max_bytes
        if dropped <= 0:
            return result
        # Held to the bound as a killed exec is: the first bytes kept, the rest counted dropped.
        kept = result.stdout.encode()[:output_max_bytes].decode(errors="ignore")
        return result.model_copy(update={"stdout": kept, "output_truncated": True, "output_bytes_dropped": dropped})

    def _run(self, cmd: list[str], stdin: bytes | None) -> ExecResult:
        if cmd[0] == "cat":
            return ExecResult(exit_code=0, stdout=(stdin or b"").decode(), stderr="")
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

    async def exec_start(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: dict[str, SecretStr] | None = None,
        timeout_seconds: float,
    ) -> SandboxExecHandle:
        raise NotImplementedError

    async def stat_path(self, path: str) -> PathEntry | None:
        if path in self.files:
            return PathEntry("file", None)
        if any(name.startswith(f"{path}/") for name in self.files):
            return PathEntry("directory", None)
        return None

    async def put_file(self, path: str, data: bytes, *, existing_directory: str) -> None:
        self.files[path] = data

    async def get_file(self, path: str) -> bytes:
        if path not in self.files:
            if any(name.startswith(f"{path.rstrip('/')}/") for name in self.files):
                raise SandboxIsADirectoryError(path)
            raise SandboxFileNotFoundError(path)
        return self.files[path]


class InMemorySandbox(ManagedSandbox):
    """The in-memory provider; ``created_keys`` and ``destroyed`` record what it was asked."""

    def __init__(self) -> None:
        super().__init__()
        self.created_keys: list[str] = []
        self.destroyed: list[tuple[str, bool]] = []
        self.disks: dict[str, dict[str, bytes]] = {}
        self.objects: dict[str, LabelledObject] = {}

    def dispatch_settings(self) -> SandboxDispatchSettings:
        return SandboxDispatchSettings()

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        key = str(spec.workspace_key)
        self.created_keys.append(key)
        files = self.disks.setdefault(key, {}) if spec.durability == "persistent" else {}
        self.objects[key] = LabelledObject(workspace_key=key, durability=spec.durability, descriptor=key)
        return InMemorySession(sandbox=self, session_id=key, workspace_key=key, files=files)

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        assert isinstance(session, InMemorySession)
        self.destroyed.append((session.workspace_key, remove_workspace))
        self.objects.pop(session.workspace_key, None)
        if remove_workspace:
            self.disks.pop(session.workspace_key, None)

    async def _list_labelled_objects(self) -> list[LabelledObject]:
        return list(self.objects.values())

    async def _destroy_labelled_object(self, obj: LabelledObject) -> bool:
        return self.objects.pop(obj.workspace_key, None) is not None


def ledger_on_fakeredis(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep every sandbox ledger of the test on one in-process Redis with Lua; return it."""
    from tai42_kit.sandbox import ledger

    redis = fakeredis.FakeAsyncRedis(decode_responses=True)

    @contextlib.asynccontextmanager
    async def _client(_settings: Any) -> AsyncIterator[Any]:
        yield redis

    monkeypatch.setattr(ledger, "default_ledger_client", _client)
    return redis
