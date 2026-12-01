"""The sessions' real-store harness: a live Postgres and Redis, an in-memory sandbox provider and a scripted kind.

OPT-IN: set ``TAI42_SKELETON_REAL_PG=1`` and ``TAI42_SKELETON_REAL_REDIS_URL``, and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres. Access control is off, so every act is the
deployment principal's.
"""

from __future__ import annotations

import asyncio
import io
import os
import tarfile
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from tai42_contract.app import tai42_app
from tai42_contract.sandbox import PreparedEnvironment, PreparedEnvironmentRef, SandboxError, SandboxSessionSpec
from tai42_contract.sandbox.models import SandboxDirEntry
from tai42_contract.sessions import AgentTemplateBody, AgentTemplateOwnership
from tai42_contract.states import StateContext
from tai42_kit.loop_bound import release_loop_bound_resources
from tai42_kit.sandbox import ManagedSandboxSession
from tai42_kit.sandbox.ledger import SessionRow
from tai42_kit.settings import reset_all_settings

from tai42_skeleton.app.instance import build_app
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.db import SKELETON_COMPONENT, skeleton_entry
from tai42_skeleton.manifest import Manifest
from tai42_skeleton.operations.sessions.kind_registry import register_agent_kind, reset_kind_registry
from tai42_skeleton.operations.sessions.template_store import agent_template_store
from tai42_skeleton.sandbox.policy import resolve_sandbox_policy
from tai42_skeleton.sessions.actor.workers import held_here, stop_holders
from tai42_skeleton.sessions.log import LoggedEvent, read_events_after
from tai42_skeleton.sessions.store import read_record, sessions_transaction
from tai42_skeleton.states.context import state_context

from ..operations.sessions._kinds import kind_item
from ..sandbox.in_memory_provider import InMemorySandbox, InMemorySession, ledger_on_fakeredis
from ._scripted_kind import ScriptedKind

pytestmark = pytest.mark.integration


class TarringSession(InMemorySession):
    """The in-memory runtime session with its directory verbs: a directory moves as a tar of its files."""

    async def put_directory(self, path: str, tar_stream: bytes) -> None:
        with tarfile.open(fileobj=io.BytesIO(tar_stream)) as archive:
            for member in archive.getmembers():
                extracted = archive.extractfile(member)
                if member.isfile() and extracted is not None:
                    self.files[f"{path.rstrip('/')}/{member.name}"] = extracted.read()

    async def get_directory(self, path: str) -> bytes:
        prefix = f"{path.rstrip('/')}/"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, data in sorted(self.files.items()):
                if name.startswith(prefix):
                    info = tarfile.TarInfo(name[len(prefix) :])
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    async def list_dir(self, path: str) -> list[SandboxDirEntry]:
        prefix = f"{path.rstrip('/')}/"
        names = {name[len(prefix) :].split("/", 1)[0] for name in self.files if name.startswith(prefix)}
        return [
            SandboxDirEntry(
                name=name, kind="file", bytes=len(self.files.get(prefix + name, b"")), modified_at=datetime.now(UTC)
            )
            for name in sorted(names)
        ]


#: What a destroy the provider fails raises, its compute ended and its disks kept.
DESTROY_FAILURE = "the provider failed the destroy after its compute ended"


class PreparingSandbox(InMemorySandbox):
    """The in-memory provider with prepared environments, a sleep that keeps the disks, their removal, and destroys
    that fail after the compute ended where a test sets them."""

    def __init__(self) -> None:
        super().__init__()
        self.prepared: list[str] = []
        self.failing_destroys = 0

    async def _prepare_environment(self, environment: PreparedEnvironment) -> PreparedEnvironmentRef:
        self.prepared.append(environment.cache_key)
        return PreparedEnvironmentRef(cache_key=environment.cache_key, ref=f"prepared-{environment.cache_key}")

    async def _remove_prepared_environment(self, prepared: PreparedEnvironmentRef) -> None:
        return None

    async def _sleep_session_resources(self, row: SessionRow, runtime: ManagedSandboxSession | None) -> None:
        self.objects.pop(row.workspace_key, None)

    async def _remove_workspace_disks(self, workspace_key: str) -> None:
        self.disks.pop(workspace_key, None)

    async def _destroy_session_resources(self, session: ManagedSandboxSession, *, remove_workspace: bool) -> None:
        """Destroy the session; while ``failing_destroys`` counts down, end its compute and then raise, disks kept."""
        assert isinstance(session, InMemorySession)
        if self.failing_destroys > 0:
            self.failing_destroys -= 1
            self.objects.pop(session.workspace_key, None)
            raise SandboxError(DESTROY_FAILURE)
        await super()._destroy_session_resources(session, remove_workspace=remove_workspace)

    async def _create_session_resources(self, spec: SandboxSessionSpec) -> ManagedSandboxSession:
        made = await super()._create_session_resources(spec)
        assert isinstance(made, InMemorySession)
        return TarringSession(sandbox=self, session_id=made.id, workspace_key=made.workspace_key, files=made.files)

    def workspace_files(self, session_id: str) -> dict[str, bytes]:
        """The files of ``session_id``'s workspace disk, by their path in the workspace."""
        prefix = f"/ws/{session_id}/"
        return {name[len(prefix) :]: data for name, data in self.disks.get(session_id, {}).items()}


#: The door every input of these tests enters through.
SESSIONS_DOOR = StateContext(door="api:sessions", candidates=None, thread=None)

_PG_OPT_IN = "TAI42_SKELETON_REAL_PG"
_REDIS_OPT_IN = "TAI42_SKELETON_REAL_REDIS_URL"


@dataclass
class SessionWorld:
    """What a test of the actor drives: the kind, the provider, the template's name."""

    kind: ScriptedKind
    sandbox: PreparingSandbox
    agent: str

    async def events(self, session_id: str) -> list[LoggedEvent]:
        return await read_events_after(session_id, 0, limit=100000)

    async def until(self, predicate: Callable[[], Any], *, timeout: float = 10.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            if await predicate():
                return
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("the condition did not hold in time")
            await asyncio.sleep(0.05)

    async def until_event(self, session_id: str, name: str, *, count: int = 1) -> list[LoggedEvent]:
        async def seen() -> bool:
            return sum(1 for event in await self.events(session_id) if event.event == name) >= count

        await self.until(seen)
        return [event for event in await self.events(session_id) if event.event == name]

    async def state(self, session_id: str) -> str:
        record = await read_record(session_id)
        assert record is not None
        return record.state

    async def opened(self, **body: Any) -> str:
        """A session of the world's template, opened to its ``session.opened``."""
        from tai42_skeleton.operations.sessions import open_session

        view = await open_session(agent=self.agent, **body)
        assert view["state"] == "opening"
        await self.until_event(view["id"], "session.opened")
        return str(view["id"])

    async def send(self, session_id: str, text: str) -> dict[str, Any]:
        """An input sent through the ``api:sessions`` door."""
        from tai42_skeleton.operations.sessions import send_session_input

        with state_context(SESSIONS_DOOR):
            return await send_session_input(session_id, text=text)

    async def released(self, session_id: str) -> None:
        """Wait for this worker's holder of ``session_id`` to release it."""

        async def gone() -> bool:
            return held_here(session_id) is None

        await self.until(gone)

    async def idle(self, session_id: str) -> None:
        """Wait for ``session_id``'s record to read ``idle``."""

        async def idle() -> bool:
            return await self.state(session_id) == "idle"

        await self.until(idle)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SessionWorld]:
    if os.environ.get(_PG_OPT_IN) not in ("1", "true", "True") or not os.environ.get(_REDIS_OPT_IN):
        pytest.skip(
            f"the session actor's real-store tests are opt-in: set {_PG_OPT_IN}=1 and {_REDIS_OPT_IN}, and point "
            "TAI_DATABASE_DEFAULT_PG_* at a live Postgres"
        )
    monkeypatch.setenv("TAI_SESSIONS_REDIS_URL", os.environ[_REDIS_OPT_IN])
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.setenv("TAI_SESSIONS_STREAM_BLOCK_SECONDS", "0.2")
    reset_all_settings()
    from tai42_kit.db import apply_migrations

    await apply_migrations([skeleton_entry()])
    app = build_app()
    tai42_app.bind(app)
    monkeypatch.setattr(app, "_manifest", Manifest.model_validate({}), raising=False)
    ledger_on_fakeredis(monkeypatch)
    sandbox = PreparingSandbox()
    sandbox.bind_policy(resolve_sandbox_policy())
    monkeypatch.setattr(app._sandbox_holder, "_sandbox", sandbox)
    reset_kind_registry()
    kind = ScriptedKind(f"scripted-{uuid.uuid4().hex[:8]}")
    register_agent_kind(kind, kind_item(kind.name))
    agent = f"assistant-{uuid.uuid4().hex[:8]}"
    await agent_template_store().create(
        agent,
        AgentTemplateBody(kind=kind.name, instructions="be brief"),
        AgentTemplateOwnership(owner=DEPLOYMENT_IDENTITY.principal or "deployment"),
    )
    with execution_identity_scope(DEPLOYMENT_IDENTITY):
        yield SessionWorld(kind=kind, sandbox=sandbox, agent=agent)
    await stop_holders()
    async with sessions_transaction() as conn:
        await conn.execute("DELETE FROM sessions WHERE agent = %s", (agent,))
        await conn.execute("DELETE FROM run_index WHERE session_id IS NOT NULL")
    reset_kind_registry()
    await release_loop_bound_resources()


__all__ = ["DESTROY_FAILURE", "SESSIONS_DOOR", "SKELETON_COMPONENT", "SessionWorld"]
