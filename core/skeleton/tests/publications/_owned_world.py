"""Publications whose bytes, sandboxes and rows are all there in memory, for the acts that end or change them whole."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.publications import PublicationOwnership, PublicationSettings, PublishedFiles, UploadSource
from tai42_contract.sandbox import SandboxPolicy, SandboxSessionSpec
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.publications.app_lanes import workspace_key
from tai42_skeleton.publications.app_rows import AppRow, Lane
from tai42_skeleton.publications.bodies import APP_KIND, content_body, empty_body, read_body
from tai42_skeleton.publications.places import app_archive_key, version_file_key
from tai42_skeleton.publications.store import PublicationRecord, publication_store

from .._deployment_settings import set_public_base_url
from .._fakes.caller_identity import bound_caller_identity
from .._fakes.live_principals import every_owner_live
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import every_role_reads_every_feature
from .._fakes.publication_app_rows import MemoryAppRows, install_app_rows
from ..sandbox.in_memory_provider import InMemorySandbox
from ._owner_names import name_the_owners

_CONTENT = PublishedFiles(count=1, bytes=5)


@dataclass
class OwnedWorld:
    """The bound app with its storage, its sandbox provider and the published apps' rows."""

    app: TaiMCP
    rows: MemoryAppRows
    storage: InMemoryBytesStorage = field(default_factory=InMemoryBytesStorage)
    sandbox: InMemorySandbox = field(default_factory=InMemorySandbox)

    async def made(self, name: str, kind: str = "files", owner: str = "alice", **owned: Any) -> PublicationRecord:
        """The publication ``name`` with one published version, its bytes in storage."""
        body = content_body(empty_body(kind), files=_CONTENT, source=UploadSource())
        ownership = PublicationOwnership(owner=owner, **owned)
        record = await publication_store().create(name, body, ownership, PublicationSettings(tools=["echo"]))
        self._stage(body)
        return record

    async def published_again(self, name: str) -> None:
        """A second version of the publication ``name``, its bytes in storage."""
        held = (await publication_store().get(name)).live.body
        body = content_body(held, files=_CONTENT, source=UploadSource())
        await publication_store().publish(name, body, live=True)
        self._stage(body)

    def _stage(self, body: Any) -> None:
        assert body.preview is not None
        key = (
            app_archive_key(body.store, body.preview)
            if body.kind == APP_KIND
            else version_file_key(body.store, body.preview, "index.html")
        )
        self.storage.put(key, b"hello")

    async def brought_up(self, record: PublicationRecord, lane: Lane = "live") -> str:
        """The sandbox of the app's lane, running, and its row; answers the sandbox's key."""
        key = workspace_key(record.document_id, lane)
        session = await self.sandbox.create_session(
            SandboxSessionSpec(
                image="app@sha256:" + "a" * 64,
                workspace_key=key,
                durability="persistent",
                home_path="/home/sandbox",
                ttl_seconds=1800,
            )
        )
        self.rows.rows[record.document_id, lane] = AppRow(session=session.id, start_outcome="ok")
        return key

    async def sandboxes(self) -> dict[str, str]:
        """The state of every sandbox that stands, by its key."""
        return {info.workspace_key: info.state for info in await self.sandbox.list_sessions()}


async def stores_of(name: str) -> set[str]:
    """The storage tokens the versions of the publication ``name`` carry."""
    return {read_body(version.body).store for version in await publication_store().versions(name)}


async def acting[T](principal: str, act: Callable[[], Awaitable[T]]) -> T:
    """``act`` as a request of ``principal``."""
    with bound_caller_identity(principal):
        return await act()


@contextmanager
def owned_world(monkeypatch: pytest.MonkeyPatch) -> Iterator[OwnedWorld]:
    """Bind an app over a fresh :class:`OwnedWorld`, access control on, publishing under ``platform.example``."""
    every_role_reads_every_feature(monkeypatch)
    every_owner_live(monkeypatch)
    name_the_owners(monkeypatch)
    set_public_base_url(monkeypatch, "https://platform.example")
    app = build_app()
    world = OwnedWorld(app=app, rows=install_app_rows(monkeypatch, MemoryAppRows()))
    world.sandbox.bind_policy(
        SandboxPolicy(egress="egress", isolation="container", scrub_transcript=False, durable=True)
    )
    with tai42_app.bound(app):
        monkeypatch.setattr(app._sandbox_holder, "_sandbox", world.sandbox)
        monkeypatch.setattr(app._storage_registry, "_provider", world.storage)
        monkeypatch.setattr(app, "_resource_manager_cache", None)
        yield world
    reset_all_settings()
