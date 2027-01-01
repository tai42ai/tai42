"""One app of ``alice``'s whose versions are real servers, run by a sandbox provider on this host."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpcore
import pytest
from tai42_contract.publications import (
    PublicationOwnership,
    PublicationSettings,
    PublicationVersionBody,
    PublishedFiles,
    SessionSource,
)
from tai42_contract.sandbox import PreparedEnvironment
from tai42_kit.sandbox import ProviderRef
from tai42_kit.sandbox.host_files import pack_host_directory
from tai42_kit.sandbox.port_stream import PortBackend
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until

from tai42_skeleton.operations.limits import effective
from tai42_skeleton.operations.limits.person import Person
from tai42_skeleton.ownership import check
from tai42_skeleton.publications import app_runtime
from tai42_skeleton.publications.app_lanes import workspace_key
from tai42_skeleton.publications.app_rows import AppRow, Lane
from tai42_skeleton.publications.app_runtime import AppUp, LaneVersion, lane_version
from tai42_skeleton.publications.bodies import content_body, empty_body
from tai42_skeleton.publications.places import app_archive_key
from tai42_skeleton.publications.store import PublicationRecord, publication_store
from tai42_skeleton.sandbox import workspace_session
from tai42_skeleton.sessions import network_tier

from .._fakes.app_storage import install_app_storage
from .._fakes.host_run_sandbox import HostRunSandbox, host_run_sandbox
from .._fakes.memory_storage import InMemoryBytesStorage
from .._fakes.ownership_check import set_ownership_gate
from .._fakes.person_limits import MemoryPersonLimits, install_person_limits
from .._fakes.publication_app_rows import MemoryAppRows, install_app_rows
from .._fakes.sandbox_profiles import profile_of, stand_profiles

ENVIRONMENT = PreparedEnvironment(image="app@sha256:" + "a" * 64, home_path="/home/sandbox")
OTHER_ENVIRONMENT = PreparedEnvironment(image="app@sha256:" + "b" * 64, home_path="/home/sandbox")

_NAME = "status"

# Each start is counted in a file beside the version's folder.
_COUNTED = "echo started >> ../starts; "


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def page_of(up: AppUp) -> str:
    """The file ``page`` of the app, asked for as a visitor's request reaches it."""
    async with httpcore.AsyncConnectionPool(network_backend=PortBackend(up.session)) as pool:
        response = await pool.request("GET", f"http://app:{up.port}/page")
    assert response.status == 200
    return response.content.decode()


@dataclass
class AppWorld:
    """The app's sandboxes, its rows and its storage. ``creating`` is set by a create, which waits on ``may_create``."""

    sandbox: HostRunSandbox
    rows: MemoryAppRows
    storage: InMemoryBytesStorage
    record: PublicationRecord
    creating: asyncio.Event = field(default_factory=asyncio.Event)
    may_create: asyncio.Event = field(default_factory=asyncio.Event)

    async def published(
        self,
        page: str,
        *,
        lane: Lane = "live",
        start: str | None = None,
        folder: str = "site",
        environment: PreparedEnvironment = ENVIRONMENT,
        profile: str | None = None,
        store: str | None = None,
    ) -> LaneVersion:
        """A new version serving ``page`` on a port of its own, or running ``start``, as ``lane`` is to run it.

        Its files are kept under ``store``, the publication's own where none is named.
        """
        port = free_port()
        held = self.record.live.body
        body = content_body(
            held if store is None else held.model_copy(update={"store": store}),
            files=PublishedFiles(count=1, bytes=len(page)),
            source=SessionSource(session="session-a", agent="assistant", agent_version=1, path=folder),
            environment=environment,
            start=_COUNTED + (start or f"exec python3 -m http.server --bind 127.0.0.1 {port}"),
            port=port,
        )
        assert body.preview is not None
        self.storage.put(app_archive_key(body.store, body.preview), await self._folder_of(page))
        saved = await publication_store().publish(_NAME, body, live=lane == "live")
        return self.asked(body, saved.version, lane, profile)

    async def _folder_of(self, page: str) -> bytes:
        """The tar of a folder whose one file, ``page``, holds ``page``."""
        folder = self.sandbox.root / "published"
        folder.mkdir(exist_ok=True)
        (folder / "page").write_text(page)
        return await pack_host_directory(str(folder))

    def asked(self, body: PublicationVersionBody, number: int, lane: Lane, profile: str | None) -> LaneVersion:
        settings = PublicationSettings(sandbox_profile=profile)
        return lane_version(self.record, settings, lane, number=number, body=body)

    def row(self, lane: Lane = "live") -> AppRow:
        return self.rows.rows[self.record.document_id, lane]

    def workspace(self, lane: Lane = "live") -> Path:
        return self.sandbox.workspace_directory(workspace_key(self.record.document_id, lane))

    def starts(self, lane: Lane = "live") -> int:
        """How many starts were run in the lane's sandbox."""
        counted = self.workspace(lane) / "starts"
        return len(counted.read_text().splitlines()) if counted.exists() else 0

    def hold_creates(self) -> None:
        """Have the next create wait until ``may_create`` is set."""
        self.creating.clear()
        self.may_create.clear()


@asynccontextmanager
async def app_world(monkeypatch: pytest.MonkeyPatch, root: Path) -> AsyncIterator[AppWorld]:
    """Stand the app, reserved and with no version of content yet, over the fixtures the host-run provider names."""

    async def readable(_principal: str, tags: Collection[str]) -> frozenset[str]:
        return frozenset(tags) & {"sandbox"}

    async def person_of(principal: str) -> Person:
        return Person(key=principal, principal_ids=(principal,))

    async def display_name(principal: str) -> str:
        return principal.capitalize()

    set_ownership_gate(monkeypatch, enable=True)
    monkeypatch.setenv("TAI_MCP_SANDBOX_EGRESS", "egress")
    reset_all_settings()
    monkeypatch.setattr(check, "principal_readable_feature_tags", readable)
    monkeypatch.setattr(effective, "person_of_principal", person_of)
    monkeypatch.setattr(network_tier, "principal_display_name", display_name)
    monkeypatch.setattr(app_runtime, "_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(workspace_session, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(app_runtime, "_LOOK_SECONDS", 0.05)
    install_person_limits(monkeypatch, MemoryPersonLimits())
    stand_profiles(monkeypatch, profile_of("small", owner="alice"), profile_of("off", owner="alice", enabled=False))
    storage = InMemoryBytesStorage()
    install_app_storage(monkeypatch, storage)
    record = await publication_store().create(
        _NAME, empty_body("app"), PublicationOwnership(owner="alice"), PublicationSettings()
    )
    async with host_run_sandbox(monkeypatch, root) as sandbox:
        world = AppWorld(sandbox, install_app_rows(monkeypatch, MemoryAppRows()), storage, record)
        world.may_create.set()
        create_compute = sandbox._create_compute

        async def held_create(*args: Any, **kwargs: Any) -> ProviderRef:
            world.creating.set()
            await park_until(world.may_create)
            return await create_compute(*args, **kwargs)

        monkeypatch.setattr(sandbox, "_create_compute", held_create)
        yield world
