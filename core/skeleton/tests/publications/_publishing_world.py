"""What a publish reads and writes, in memory: a session and its workspace, the stored files and the storage."""

from __future__ import annotations

import io
import tarfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from tai42_contract.sandbox import SandboxFileNotFoundError
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_skeleton.app import instance
from tai42_skeleton.operations.errors import NotFoundError
from tai42_skeleton.operations.limits.store import PersonLimitsOverride
from tai42_skeleton.operations.publications import publish
from tai42_skeleton.operations.sessions.session_files import WorkspaceRead
from tai42_skeleton.publications import sources
from tai42_skeleton.sessions.kind_registry import InstalledKind

from .._fakes.app_storage import install_app_storage
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.stored_file_ownership import MemoryStoredFileOwnership, install_stored_file_ownership
from ..operations.sessions._kinds import NeutralKind, kind_item
from ._making_world import PersonLimits, stand_making_world

#: The one session there is, ``alice``'s.
SESSION = "0b9e4c7e-0000-4000-8000-000000000001"

#: The agent and the version of its template the session runs.
AGENT = ("assistant", 3)


def session_record(**over: Any) -> SessionRecord:
    now = datetime.now(UTC)
    unset = ["key", "origin", "forked_from", "cpu", "memory_mb", "disk_class", "sandbox_session_id", "holder"]
    unset += ["last_turn_at", "last_work_at", "last_files_at", "closed_at", "kind_state_until", "removal_at"]
    unset += ["lease_until"]
    fields: dict[str, Any] = {
        **dict.fromkeys(unset),
        "owner": "alice",
        "id": SESSION,
        "agent": AGENT[0],
        "agent_version": AGENT[1],
        "built_version": AGENT[1],
        "started_builds": [],
        "kind": "neutral",
        "state": "idle",
        "keep_running": False,
        "sandbox_profile": "default",
        "network": "none",
        "idle_seconds": 1800,
        "opened_at": now,
        "expires_at": now + timedelta(days=1),
        "expiry_cause": "lifetime",
        "open_work": {},
    }
    return SessionRecord.model_validate({**fields, **over})


def folder_tar(files: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    """The tar of a folder rooted at its content, as a sandbox answers it."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        folders = {name.rsplit("/", 1)[0] for name in files if "/" in name}
        for folder in [".", *(f"./{name}" for name in sorted(folders))]:
            info = tarfile.TarInfo(folder)
            info.type = tarfile.DIRTYPE
            archive.addfile(info)
        for name, data in files.items():
            info = tarfile.TarInfo(f"./{name}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(f"./{name}")
            info.type, info.linkname = tarfile.SYMTYPE, target
            archive.addfile(info)
    return buffer.getvalue()


class LoggedStorage(InMemoryBytesStorage):
    """The storage, whose writes of more than ``room`` objects fail."""

    room = 1_000_000

    async def upload_bytes(self, path: str, data: bytes, content_type: str | None = None) -> None:
        if len(self.items) >= self.room:
            raise ConnectionError("the storage is full")
        await super().upload_bytes(path, data, content_type)


@dataclass
class PublishingWorld:
    """``workspace`` holds a file's bytes, or a folder's tar, at each path of the session's workspace."""

    limits: PersonLimits
    storage: LoggedStorage
    stored: MemoryStoredFileOwnership
    session: SessionRecord = field(default_factory=session_record)
    workspace: dict[str, WorkspaceRead] = field(default_factory=dict[str, WorkspaceRead])
    templates_read: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])

    def limit(self, **values: Any) -> None:
        self.limits.override = PersonLimitsOverride(**values)

    def put_file(self, path: str, data: bytes) -> None:
        self.workspace[path] = WorkspaceRead(data, directory=False)

    def put_folder(self, path: str, files: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
        tar = folder_tar(files, links)
        self.workspace[path] = WorkspaceRead(tar, directory=True)
        return tar

    def store_file(self, resource_id: str, data: bytes, owner: str = "alice", **ownership: Any) -> None:
        self.storage.put(resource_id, data)
        self.stored.own(resource_id, owner, **ownership)

    async def reached_session(self, session_id: str) -> SessionRecord:
        if session_id != self.session.id:
            raise NotFoundError(f"session {session_id} is not yours")
        return self.session

    async def get_session_file(self, session_id: str, path: str) -> WorkspaceRead:
        assert session_id == self.session.id
        try:
            return self.workspace[path]
        except KeyError:
            raise NotFoundError("no such file") from SandboxFileNotFoundError(path)

    async def held_template_at(self, name: str, version: int) -> AgentTemplate:
        self.templates_read.append((name, version))
        return AgentTemplate(name=name, version=version, kind="neutral", instructions="i")


def stand_publishing_world(monkeypatch: pytest.MonkeyPatch) -> PublishingWorld:
    """Stand ``alice``'s session, the stored files and the storage, with every person's limits."""
    limits = stand_making_world(monkeypatch)
    monkeypatch.setattr(publish, "effective_limits", limits.effective)
    storage = LoggedStorage()
    install_app_storage(monkeypatch, storage)
    # The app keeps the manager it once built, over the storage it then had.
    monkeypatch.setattr(instance.app, "_resource_manager_cache", None)
    stored = install_stored_file_ownership(monkeypatch, MemoryStoredFileOwnership())
    world = PublishingWorld(limits, storage, stored)
    installed = InstalledKind(cast("Any", NeutralKind()), kind_item().description)
    kinds: Callable[[str], InstalledKind | None] = {"neutral": installed}.get
    monkeypatch.setattr(sources, "reached_session", world.reached_session)
    monkeypatch.setattr(sources, "get_session_file", world.get_session_file)
    monkeypatch.setattr(sources, "held_template_at", world.held_template_at)
    monkeypatch.setattr(sources, "installed_kind", kinds)
    return world
