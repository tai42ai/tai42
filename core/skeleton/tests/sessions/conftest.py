"""The sessions' real-store harness: a live Postgres and Redis, an in-memory sandbox provider and a scripted kind.

Needs a live backend: set ``TAI42_SKELETON_REAL_PG=1`` and ``TAI42_SKELETON_REAL_REDIS_URL``, and point
``TAI_DATABASE_DEFAULT_PG_*`` at a live Postgres whose user may create a database. Access control is off, so every
act is the deployment principal's.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import posixpath
import tarfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import CoroutineType
from typing import Any, ClassVar, LiteralString, NoReturn, cast, override

import psycopg
import pytest
from psycopg import sql
from pydantic import JsonValue
from starlette.requests import Request
from tai42_contract.agent_kinds import EngineOrigin, SessionRuntime, TurnRuntime
from tai42_contract.connectors.models import ConnectionCredential, ResolvedConnection
from tai42_contract.interactions import AskAnswer, MediaKind, MediaNotFoundError
from tai42_contract.media_formats import ConversionLine
from tai42_contract.retry import RetryLevel
from tai42_contract.sandbox import (
    SESSION_MARKER_NAME,
    PreparedEnvironment,
    ProviderCapabilities,
    SandboxEnvironmentCapability,
    SandboxError,
    SandboxIsolation,
)
from tai42_contract.sandbox.models import SandboxDirEntry
from tai42_contract.sessions import AgentTemplate, AgentTemplateBody, AgentTemplateOwnership
from tai42_contract.states import StateContext
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient
from tai42_kit.db import database_settings
from tai42_kit.sandbox import ClaimRenewal, ProviderRef, ReadyEnvironment
from tai42_kit.settings import reset_all_settings
from tai42_kit.time_testing import park_until, poll_until, wait_reached

from tai42_skeleton.app.media_claiming_kinds import register_platform_claiming_kinds
from tai42_skeleton.app.platform_owned_kinds import register_platform_owned_kinds
from tai42_skeleton.app.server import TaiMCP
from tai42_skeleton.authz.execution import execution_identity_scope
from tai42_skeleton.authz.identity import DEPLOYMENT_IDENTITY
from tai42_skeleton.authz.refusals import IdentityBindError
from tai42_skeleton.channels.notifications_sink import read_notifications
from tai42_skeleton.conversations.cache import get_conversations_manager
from tai42_skeleton.conversations.media_meta import InboundMediaMetaStore
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.db.transactions import skeleton_transaction
from tai42_skeleton.interactions.ask.shape import AskShape
from tai42_skeleton.interactions.asker_context import SessionAsker
from tai42_skeleton.interactions.served_media import ServedMediaRecord
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.sessions import input_seam
from tai42_skeleton.operations.sessions.doors import API_SESSIONS_DOOR
from tai42_skeleton.ownership.registry import OwnershipRegistry
from tai42_skeleton.runs.models import RunRow
from tai42_skeleton.runs.store import get_run_index_store
from tai42_skeleton.sandbox.policy import resolve_sandbox_policy
from tai42_skeleton.sessions import address_reply, route_turn
from tai42_skeleton.sessions.actor import held as held_module
from tai42_skeleton.sessions.actor import holder as holder_module
from tai42_skeleton.sessions.actor import inbox, turn_binds, turns
from tai42_skeleton.sessions.actor.bridge import BridgeEndWriter, BridgeEventWriter, CallEnd
from tai42_skeleton.sessions.actor.held import HeldSession, Hold, RunningTurn
from tai42_skeleton.sessions.actor.holder import Holder
from tai42_skeleton.sessions.actor.running_holders import _HOLDERS, held_here, stop_holders
from tai42_skeleton.sessions.actor.workers import hold_and_serve
from tai42_skeleton.sessions.address_reply import SessionReply
from tai42_skeleton.sessions.attach import attach_frames
from tai42_skeleton.sessions.input_binding import BoundInput, InputBinding
from tai42_skeleton.sessions.input_shaping import ShapedInput, ShapedLine
from tai42_skeleton.sessions.input_step_refusal import refused_as_start_program_failure
from tai42_skeleton.sessions.kind_registry import register_agent_kind, reset_kind_registry
from tai42_skeleton.sessions.log import LoggedEvent, read_events_after
from tai42_skeleton.sessions.queue import pending_commands
from tai42_skeleton.sessions.reaper import walk_session
from tai42_skeleton.sessions.route_turn import RouteTurnOpening
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.template_store import agent_template_store
from tai42_skeleton.sessions.turn_rows import turn_run_id
from tai42_skeleton.sessions.writes import SessionWrite
from tai42_skeleton.states.context import state_context

from .._env_gated_tiers import require_real_pg, require_real_redis
from .._platform_chains import apply_platform_chains
from .._store_sql import execute_store_sql
from ..operations.sessions._kinds import kind_item
from ..sandbox.in_memory_provider import InMemorySandbox, InMemorySession
from ._scripted_kind import ScriptedKind

pytestmark = pytest.mark.integration


class TarringSession(InMemorySession):
    """The in-memory runtime session with its directory verbs: a directory moves as a tar of its files."""

    async def _put_directory(self, path: str, tar_stream: bytes, *, existing_directory: str) -> None:
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:") as archive:
            for member in archive.getmembers():
                extracted = archive.extractfile(member)
                if member.isfile() and extracted is not None:
                    self.files[posixpath.normpath(posixpath.join(path, member.name))] = extracted.read()

    async def _get_directory(self, path: str) -> bytes:
        prefix = f"{path.rstrip('/')}/"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            root = tarfile.TarInfo(".")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            for name, data in sorted(self.files.items()):
                if name.startswith(prefix):
                    info = tarfile.TarInfo(f"./{name[len(prefix) :]}")
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    async def _list_dir(self, path: str) -> list[SandboxDirEntry]:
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
    """The in-memory provider with prepared environments, directory verbs, disk classes and resource caps where a test
    offers them, and destroys that fail after the compute ended where a test sets them."""

    session_cls: ClassVar[type[InMemorySession]] = TarringSession

    def __init__(self) -> None:
        super().__init__()
        self.prepared: list[str] = []
        self.failing_destroys = 0
        self.offers_disk_classes = False
        self.offers_caps = False

    async def capabilities(self) -> ProviderCapabilities:
        environment = SandboxEnvironmentCapability(form="directory", custom_image=True)
        return (await super().capabilities()).model_copy(
            update={
                "environment": environment,
                "disk_classes": self.offers_disk_classes,
                "caps": self.offers_caps,
            }
        )

    async def _prepare_environment(
        self, definition: PreparedEnvironment, cache_key: str, renew: ClaimRenewal, *, isolation: SandboxIsolation
    ) -> ReadyEnvironment:
        self.prepared.append(cache_key)
        return ReadyEnvironment(mount=None, provider_ref={"prepared": cache_key})

    async def _environment_stands(self, cache_key: str, environment: ReadyEnvironment) -> bool:
        return cache_key in self.prepared

    async def _remove_environment(self, cache_key: str) -> None:
        return None

    async def _destroy_compute(self, provider_ref: ProviderRef) -> bool:
        """End the compute; while ``failing_destroys`` counts down, end it and then raise."""
        if self.failing_destroys > 0:
            self.failing_destroys -= 1
            self.objects.pop(str(provider_ref["id"]), None)
            raise SandboxError(DESTROY_FAILURE)
        return await super()._destroy_compute(provider_ref)

    def workspace_files(self, session_id: str) -> dict[str, bytes]:
        """The files of ``session_id``'s workspace disk but the platform's marker, by their path in the workspace."""
        prefix = f"/ws/{session_id}/"
        files = {name[len(prefix) :]: data for name, data in self.disks.get(session_id, {}).items()}
        files.pop(SESSION_MARKER_NAME, None)
        return files


#: The door every input of these tests enters through.
SESSIONS_DOOR = StateContext(door=API_SESSIONS_DOOR.name, candidates=None, thread=None)


def _set_event() -> asyncio.Event:
    event = asyncio.Event()
    event.set()
    return event


@dataclass
class RecordedRouteTurn:
    """One route's turn the holder opened: what on, the input and binding it gave, how often the holder had it start its
    working sign, whether the holder had it hand."""

    opening: RouteTurnOpening
    turns: RecordedRouteTurns
    input: ShapedInput
    binding: InputBinding | None
    signs_started: int = 0
    handed: bool = False

    @property
    def shaped(self) -> ShapedInput | None:
        return self.input if self.binding is not None else None

    @property
    def route_name(self) -> str:
        return self.opening.route_name

    @property
    def conversions(self) -> Sequence[ConversionLine]:
        return self.turns.conversions

    @property
    def route_owner(self) -> str:
        return self.turns.route_owner

    def start_sign(self) -> None:
        self.signs_started += 1

    async def hand(self) -> None:
        if self.turns.hand_raises is not None:
            raise self.turns.hand_raises
        self.handed = True


@dataclass
class RecordedRouteTurns:
    """The route's side of each route-delivered turn, recorded in place of the conversations bridge.

    Each opened turn gives ``injected`` (else the input as written, with ``lines``) and runs under ``binding``;
    ``builds_none`` has it build no input, as a start program's null; ``admits`` are the media its start program adds,
    admitted to the input before the opening goes on, a refusal failing it as the start program's; ``open_raises``
    and ``hand_raises`` have the step raise. ``conversions`` and ``route_owner`` are the route's. An opening sets
    ``opening_reached``, then waits for ``hold_open``. ``ends`` holds each settle and take-back, in order.
    ``applied`` holds each apply of a turn's binding's updates, ``(bound, value, input_id, answers_reply)``, recorded in
    place of the states side; ``apply_raises`` has it raise.
    """

    opened: list[RecordedRouteTurn] = field(default_factory=list[RecordedRouteTurn])
    taken_back: list[str] = field(default_factory=list[str])
    ends: list[tuple[str, str, list[str]]] = field(default_factory=list[tuple[str, str, list[str]]])
    applied: list[tuple[BoundInput, JsonValue, str, bool]] = field(
        default_factory=list[tuple[BoundInput, JsonValue, str, bool]]
    )
    injected: ShapedInput | None = None
    lines: list[ShapedLine] = field(default_factory=list[ShapedLine])
    binding: InputBinding | None = None
    conversions: list[ConversionLine] = field(default_factory=list[ConversionLine])
    route_owner: str = "alice"
    builds_none: bool = False
    admits: list[str] = field(default_factory=list[str])
    open_raises: BaseException | None = None
    hand_raises: BaseException | None = None
    apply_raises: BaseException | None = None
    opening_reached: asyncio.Event = field(default_factory=asyncio.Event)
    hold_open: asyncio.Event = field(default_factory=_set_event)

    async def open(self, opening: RouteTurnOpening) -> RecordedRouteTurn | None:
        self.opening_reached.set()
        await park_until(self.hold_open)
        if self.admits:
            built = ShapedInput(text=opening.body.text, attachments=[*opening.body.attachments, *self.admits])
            with refused_as_start_program_failure():
                await opening.admit_input(built, opening.body.attachments)
        if self.open_raises is not None:
            raise self.open_raises
        if self.builds_none:
            return None
        written = ShapedInput(text=opening.body.text, attachments=opening.body.attachments, unseen=list(self.lines))
        opened = RecordedRouteTurn(opening=opening, turns=self, input=self.injected or written, binding=self.binding)
        self.opened.append(opened)
        return opened

    async def apply(self, bound: BoundInput, value: JsonValue, input_id: str, answers_reply: bool) -> None:
        self.applied.append((bound, value, input_id, answers_reply))
        if self.apply_raises is not None:
            raise self.apply_raises

    async def settle(self, message_id: str, reply_ids: Sequence[str]) -> None:
        self.ends.append(("settle", message_id, list(reply_ids)))

    async def take_back(self, message_id: str) -> None:
        self.taken_back.append(message_id)
        self.ends.append(("take_back", message_id, []))


@dataclass
class SessionWorld:
    """What a test of the actor drives: the kind, the provider, the template's name, the route's side of its turns."""

    kind: ScriptedKind
    sandbox: PreparingSandbox
    agent: str
    route_turns: RecordedRouteTurns = field(default_factory=RecordedRouteTurns)
    naming_agents: list[str] = field(default_factory=list[str])
    profiles: list[str] = field(default_factory=list[str])

    @property
    def runtime(self) -> SessionRuntime:
        """The runtime the actor handed the kind at its start; the kind has started."""
        runtime = self.kind.runtime
        assert runtime is not None
        return runtime

    async def events(self, session_id: str) -> list[LoggedEvent]:
        return await read_events_after(session_id, 0, limit=100000)

    async def events_named(self, session_id: str, name: str) -> list[LoggedEvent]:
        """Each event of ``session_id``'s log named ``name``, in order."""
        return [event for event in await self.events(session_id) if event.event == name]

    async def until_event(self, session_id: str, name: str, *, count: int = 1) -> list[LoggedEvent]:
        async def seen() -> bool:
            return len(await self.events_named(session_id, name)) >= count

        await poll_until(seen)
        return await self.events_named(session_id, name)

    async def state(self, session_id: str) -> str:
        record = await read_record(session_id)
        assert record is not None
        return record.state

    async def opened(self, **body: Any) -> str:
        """A session of the world's template, or of the ``agent`` given, opened to its ``session.opened``."""
        from tai42_skeleton.operations.sessions import open_session

        view = await open_session(**{"agent": self.agent, **body})
        assert view["state"] == "opening"
        await self.until_event(view["id"], "session.opened")
        return str(view["id"])

    async def agent_naming(self, *tools: str) -> str:
        """A template of the world's kind naming ``tools``, its sessions deleted with the world's; its name."""
        return await self._agent(tools=list(tools))

    async def agent_retrying(self, retry: RetryLevel) -> str:
        """A template of the world's kind whose tools are called at ``retry``, deleted as :meth:`agent_naming`'s; its
        name."""
        return await self._agent(retry=retry)

    async def agent_under(self, profile: str) -> str:
        """A template of the world's kind under the sandbox ``profile``, deleted as :meth:`agent_naming`'s; its name."""
        return await self._agent(sandbox_profile=profile)

    async def sandbox_profile(self, **limits: Any) -> str:
        """A profile of the deployment's holding ``limits``, idle after ten minutes unless they say, deleted as
        :meth:`agent_naming`'s; its name."""
        values = {"network": None, "cpu": None, "memory_mb": None, "disk_class": None, "idle_seconds": 600, **limits}
        name = f"profile-{uuid.uuid4().hex[:8]}"
        await execute_store_sql(
            "INSERT INTO sandbox_profiles (name, network, cpu, memory_mb, disk_class, idle_seconds, ownership) "
            'VALUES (%s, %s, %s, %s, %s, %s, \'{"owner": "deployment"}\')',
            (name, *values.values()),
        )
        self.profiles.append(name)
        return name

    async def _agent(self, **fields: Any) -> str:
        name = f"naming-{uuid.uuid4().hex[:8]}"
        await agent_template_store().create(
            name,
            AgentTemplateBody(kind=self.kind.name, instructions="be brief", **fields),
            AgentTemplateOwnership(owner=DEPLOYMENT_IDENTITY.principal or "deployment"),
        )
        self.naming_agents.append(name)
        return name

    async def send(self, session_id: str, text: str) -> dict[str, Any]:
        """An input sent through the ``api:sessions`` door."""
        from tai42_skeleton.operations.sessions import send_session_input

        with state_context(SESSIONS_DOOR):
            return await send_session_input(session_id, text=text)

    async def kept_reach(self, session_id: str) -> list[str] | None:
        """The tool reach kept on ``session_id``'s row."""
        async with skeleton_transaction() as conn:
            cursor = await conn.execute("SELECT tool_reach FROM sessions WHERE id = %s", (session_id,))
            (reach,) = await cursor.fetchone()
        return reach

    async def released(self, session_id: str) -> None:
        """Wait for this worker's holder of ``session_id`` to release it."""

        async def gone() -> bool:
            return held_here(session_id) is None

        await poll_until(gone)

    async def idle(self, session_id: str) -> None:
        """Wait for ``session_id``'s record to read ``idle``."""

        async def idle() -> bool:
            return await self.state(session_id) == "idle"

        await poll_until(idle)

    async def until_destroyed(self, session_id: str) -> None:
        """Wait for the compute of ``session_id``'s sandbox to be destroyed."""

        async def destroyed() -> bool:
            return session_id in self.sandbox.destroyed

        await poll_until(destroyed)

    async def until_holder_failed(self, caplog: pytest.LogCaptureFixture, session_id: str) -> None:
        """Wait for the holder of ``session_id`` to have ended with a failure, as its task's end logged it."""

        async def failed() -> bool:
            return bool(holder_failures(caplog, session_id))

        await poll_until(failed)

    async def until_hold_ended(self, holder: Holder) -> None:
        """Wait for ``holder``'s hold to have ended."""

        async def ended() -> bool:
            return holder.held.hold.ended

        await poll_until(ended)

    async def until_kind_called(self, call: str) -> None:
        """Wait for the kind to have been called with ``call``."""

        async def called() -> bool:
            return call in self.kind.calls

        await poll_until(called)

    async def until_removed(self, session_id: str) -> None:
        """Wait for ``session_id``'s record to be gone."""

        async def removed() -> bool:
            return await read_record(session_id) is None

        await poll_until(removed)

    async def until_input_pending(self, session_id: str) -> None:
        """Wait for an ``input`` command of ``session_id`` to be pending."""

        async def pending() -> bool:
            return await input_pending(session_id)

        await poll_until(pending)

    async def event_names(self, session_id: str) -> list[str]:
        """The name of each event of ``session_id``'s log, in order."""
        return [event.event for event in await self.events(session_id)]

    async def final_texts(self, session_id: str) -> list[str]:
        """The text of each ``message.final`` of ``session_id``'s log, in order."""
        return [event.data["text"] for event in await self.events_named(session_id, "message.final")]

    async def opened_with_a_turn(self) -> str:
        """A session opened, its first input's turn ended and its record back to ``idle``."""
        session_id = await self.opened()
        await self.send(session_id, "hi")
        await self.until_event(session_id, "turn.ended")
        await self.idle(session_id)
        return session_id

    async def kept_running_then_failed(self) -> str:
        """A released ``keep_running`` session that ran one turn and then failed, its compute ended; from here on no
        engine starts."""
        session_id = await self.opened(keep_running=True)
        await self.send(session_id, "hi")
        await self.until_event(session_id, "turn.ended")
        await self.idle(session_id)
        await listener_fails(self)
        await self.until_destroyed(session_id)
        await self.released(session_id)
        self.kind.start_raises = "engine down"
        return session_id

    async def opened_with_an_engine_turn(self, **body: Any) -> tuple[str, TurnRuntime]:
        """A session, opened as :meth:`opened`, held running with an engine-originated turn open on frame ``fe1``: its
        id and the turn."""
        session_id = await self.opened(keep_running=True, **body)
        return session_id, await self.runtime.open_turn(ENGINE_ORIGIN, "fe1")

    async def turn_held(self, session_id: str, text: str, *, turn: int = 1) -> None:
        """Send ``text`` with the kind holding its turns: the session's ``turn``-th turn has started and runs until
        ``kind.hold_turn`` is set."""
        self.kind.hold_turn.clear()
        await self.send(session_id, text)
        await self.until_turn_running(session_id, turn)

    async def until_turn_running(self, session_id: str, turn: int) -> None:
        """Wait for this worker's holder of ``session_id`` to run its ``turn``-th turn.

        The holder takes the turn up after its ``turn.started`` commits, so the logged event alone does not show it.
        """

        def running() -> bool:
            holder = held_here(session_id)
            return holder is not None and holder.held.turn is not None and holder.held.turn.number == turn

        await poll_until(running)

    async def until_work_open(self, session_id: str, work_id: str) -> None:
        """Wait for this worker's holder of ``session_id`` to read ``work_id`` open, as the work's acts read it.

        The holder reads the work open after its ``background.started`` commits, so the logged event alone does not
        show it.
        """

        def open_here() -> bool:
            holder = held_here(session_id)
            return holder is not None and holder.work_is_open(work_id)

        await poll_until(open_here)

    async def input_held_in_its_start(self, text: str) -> tuple[str, asyncio.Task[dict[str, Any]]]:
        """A released session whose input ``text`` waits in ``kind.start`` until ``kind.hold_start`` is set: its id and
        the send's task, whose answer waits on the start."""
        session_id = await self.opened()
        await self.released(session_id)
        self.kind.hold_start.clear()
        sending = asyncio.create_task(self.send(session_id, text))
        await self.until_kind_called("start held")
        return session_id, sending


def running_turn(*, input_id: str | None, door: str) -> RunningTurn:
    """The first turn of a held session, taken at ``door`` (from ``input_id``, where an input started it)."""
    return RunningTurn(
        number=1,
        command_id=1,
        input_id=input_id,
        door=door,
        principal="p-1",
        key=None,
        run_id="turn-s-1-1",
        started_at=datetime.now(UTC),
    )


def held_session(
    hold: Hold,
    *,
    session_id: str = "s-1",
    kind: Any = None,
    record: Any = None,
    sandbox: Any = None,
    held_under: str | None = None,
) -> HeldSession:
    """A held view of ``session_id`` under ``hold``, with a bare template, its kind, record and compute those given."""
    return HeldSession(
        session_id=session_id,
        hold=hold,
        kind=cast(Any, kind),
        template=AgentTemplate(name="assistant", version=1, kind="scripted", instructions="be brief"),
        record=cast(Any, record),
        sandbox=cast(Any, sandbox),
        held_under=held_under,
    )


def ended_hold() -> Hold:
    """A hold of token ``t-1`` that has ended."""
    hold = Hold("t-1")
    hold.end()
    return hold


def holding_until(monkeypatch: pytest.MonkeyPatch, holder: Holder, ends: asyncio.Event) -> Holder:
    """``holder`` whose hold runs no store work: it renews and listens on nothing and drains until ``ends`` is set."""

    async def forever() -> None:
        await asyncio.Event().wait()

    async def drain() -> None:
        await park_until(ends)

    monkeypatch.setattr(holder, "_renew", forever)
    monkeypatch.setattr(holder, "_listen", forever)
    monkeypatch.setattr(holder, "_drain", drain)
    return holder


async def turn_held_open(world: SessionWorld, text: str, **body: Any) -> tuple[str, Holder, asyncio.Task[None]]:
    """A session opened with ``body`` whose input ``text`` has its turn held running; its holder and the holder's
    task."""
    session_id = await world.opened(**body)
    await world.turn_held(session_id, text)
    holder, task = _HOLDERS[session_id]
    return session_id, holder, task


async def hold_ended(task: asyncio.Task[None]) -> BaseException | None:
    """What a holder's task ended with, once it ended and its end was recorded within ``WAIT_TIMEOUT_S``: its
    failure, or ``None``.

    A task's done callbacks run in the order they were added, so the one added here runs after the end the worker
    records on its own callback.
    """
    recorded = asyncio.Event()
    task.add_done_callback(lambda _: recorded.set())
    await wait_reached(recorded, "the holder's recorded end")
    return task.exception()


def failing_after_its_write(monkeypatch: pytest.MonkeyPatch) -> ConnectionError:
    """The seam's step after the input's write runs, then raises: the failure it raises."""
    failure = ConnectionError("the database went away")
    started_here = input_seam._turn_started_here

    async def started_then_failed(session_id: str, command_id: int, started: asyncio.Future[int | None]) -> None:
        await started_here(session_id, command_id, started)
        raise failure

    monkeypatch.setattr(input_seam, "_turn_started_here", started_then_failed)
    return failure


def holder_failures(caplog: pytest.LogCaptureFixture, session_id: str) -> list[BaseException]:
    """The failures the holder of ``session_id`` ended with, as its task's end logged them."""
    return [
        record.exc_info[1]
        for record in caplog.records
        if record.getMessage() == f"session {session_id}: its holder failed"
        and record.exc_info is not None
        and record.exc_info[1] is not None
    ]


def raised_after_failure(caplog: pytest.LogCaptureFixture, session_id: str) -> list[str]:
    """The warnings of ``session_id``'s kind calls that raised beside the kind's failure executed at their exit."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
        and record.getMessage().startswith(f"session {session_id}: the kind raised beside its failure")
    ]


def resolved_connection(*, shared: bool, expires_at: datetime | None = None) -> ResolvedConnection:
    """The connection ``conn-1`` of the ``acme`` connector as a resolver hands it: ``shared`` or the owner's own, its
    token expiring at ``expires_at``."""
    return ResolvedConnection(
        id="conn-1",
        connector_id="acme",
        connector_display_name="Acme",
        way="oauth",
        kind="oauth",
        owner="alice",
        shared=shared,
        enabled_sub_services=[],
        single=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        credential_written_at=datetime(2026, 1, 1, tzinfo=UTC),
        expires_at=expires_at,
        credential=ConnectionCredential(),
    )


#: The bind's cause for a session whose own key is disabled.
OWN_KEY_DISABLED = "its key is disabled"


def own_key_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """The session's own identity refused at its bind, as a disabled key is: its door's bind text."""

    async def refused(key: str, *, door: str) -> Any:
        raise IdentityBindError(door=door, cause=OWN_KEY_DISABLED)

    monkeypatch.setattr(turn_binds, "rebuild_door_identity", refused)


#: The ``engine`` door's bind text of a session whose own key is disabled.
OWN_KEY_UNBOUND = f"the engine door's identity cannot be bound: {OWN_KEY_DISABLED}"

#: The kind's failure its listener writes outside a turn.
LISTENER_LOST = {"code": "engine_lost", "message": "listener lost"}

#: The origin of an engine-originated turn the scripted kind opens.
ENGINE_ORIGIN = EngineOrigin(kind="scheduled-wakeup")


async def listener_fails(world: SessionWorld) -> None:
    """The kind's listener fails the session from a task of its own; its ``fail`` returned."""
    await asyncio.create_task(world.runtime.fail(**LISTENER_LOST))


async def listener_written(world: SessionWorld) -> None:
    """Wait for the kind's one listener to have returned from its ``fail``: the row written."""

    async def written() -> bool:
        return len(world.kind.listeners) == 1 and world.kind.listeners[0].done()

    await poll_until(written)
    assert world.kind.listeners[0].exception() is None


async def listener_released(world: SessionWorld) -> None:
    """Release the kind's held listener and wait for its ``fail`` to have been written."""
    world.kind.hold_listener.set()
    await listener_written(world)


async def lease_lapsed(*session_ids: str) -> None:
    """Lapse the lease on each of ``session_ids``: its holder lost, the session the next holder's to take."""
    async with skeleton_transaction() as conn:
        await conn.execute(
            "UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = ANY(%s)", (list(session_ids),)
        )


async def engine_turn_left_by_a_lost_holder(world: SessionWorld) -> str:
    """A session whose holder opened an engine turn and was lost with it open, its lease lapsed; its id."""
    session_id, _ = await world.opened_with_an_engine_turn()
    await holder_lost(session_id)
    return session_id


async def holder_lost(session_id: str) -> None:
    """This worker's holders stop and the lease on ``session_id`` lapses, as when its worker is lost."""
    await stop_holders()
    await lease_lapsed(session_id)


async def taken_by_the_next_holder(session_id: str, *also_lapsed: str) -> Holder:
    """Once the leases on ``session_id`` and ``also_lapsed`` lapsed, the holder this worker takes of ``session_id``; it
    was taken."""
    await lease_lapsed(session_id, *also_lapsed)
    holder = await hold_and_serve(session_id)
    assert holder is not None
    return holder


async def taken_by_another_worker(session_id: str) -> None:
    """Another worker takes the hold on ``session_id``: the row's holder is no longer this worker's."""
    async with skeleton_transaction() as conn:
        await conn.execute("UPDATE sessions SET holder = 'another-worker' WHERE id = %s", (session_id,))


#: The write that puts each of a session's moments in the past: a deadline a second ago, its activity a day ago.
_PAST_MOMENTS: dict[str, LiteralString] = {
    "expires_at": "UPDATE sessions SET expires_at = now() - interval '1 second' WHERE id = %s",
    "removal_at": "UPDATE sessions SET removal_at = now() - interval '1 second' WHERE id = %s",
    "opened_at": "UPDATE sessions SET opened_at = now() - interval '1 day' WHERE id = %s",
    "idle": "UPDATE sessions SET last_turn_at = now() - interval '1 day', opened_at = now() - interval '1 day' "
    "WHERE id = %s",
}


async def moment_past(session_id: str, moment: str) -> None:
    """Put ``session_id``'s ``moment`` in the past: ``expires_at``, ``removal_at``, ``opened_at``, or ``idle`` — its
    last turn and its open."""
    async with skeleton_transaction() as conn:
        await conn.execute(_PAST_MOMENTS[moment], (session_id,))


async def walked(session_id: str) -> None:
    """Walk ``session_id`` now, its record as the store holds it."""
    record = await read_record(session_id)
    assert record is not None
    await walk_session(record, datetime.now(UTC))


async def removed_by_the_retention(world: SessionWorld, session_id: str) -> None:
    """Have the walk expire ``session_id`` past its lifetime, then remove it past its retention."""
    await world.released(session_id)
    await moment_past(session_id, "expires_at")
    await walked(session_id)
    await world.until_event(session_id, "session.expired")
    await world.released(session_id)
    await moment_past(session_id, "removal_at")
    await moment_past(session_id, "idle")
    await walked(session_id)
    await world.until_removed(session_id)


async def input_pending(session_id: str) -> bool:
    """Whether an ``input`` command of ``session_id`` is still pending."""
    return any(command.kind == "input" for command in await pending_commands(session_id))


def conversations_on_the_real_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the conversations store, the media door's metadata among it, on the live Redis of these tests."""
    monkeypatch.setenv("CONVERSATIONS_REDIS_URL", require_real_redis("the conversations store's live Redis"))
    reset_all_settings()


@pytest.fixture
def media_store(world: SessionWorld, monkeypatch: pytest.MonkeyPatch) -> InboundMediaMetaStore:
    """The media door's metadata store on the live Redis of these tests, the platform's claiming kinds registered;
    each media a record owns served from memory."""
    conversations_on_the_real_redis(monkeypatch)
    register_platform_claiming_kinds()
    store = get_conversations_manager().media_meta

    async def served(media_id: str, *, max_bytes: int | None) -> ServedMediaRecord:
        meta = await store.get(media_id)
        if meta is None or meta.pending:
            raise MediaNotFoundError("stored media not found")
        return ServedMediaRecord(
            mime="text/plain", data=b"notes", kind=MediaKind.DOCUMENT, filename="notes.txt", expires_in=60
        )

    monkeypatch.setattr(inbox, "load_served_media", served)
    return store


def notifications_on_the_real_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the owner's notifications feed write to the live Redis of these tests."""
    monkeypatch.setenv("INTERACTIONS_REDIS_URL", require_real_redis("the notifications feed's live Redis"))
    reset_all_settings()


async def owner_notices(session_id: str) -> list[str]:
    """The messages of the owner's notifications feed that name ``session_id``."""
    record = await read_record(session_id)
    assert record is not None
    feed = await read_notifications(record.owner, deployment_wide=False)
    return [stored["message"] for stored in feed if session_id in stored["message"]]


async def lease_until(session_id: str) -> datetime | None:
    """The end of the lease on ``session_id`` as the store holds it."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute("SELECT lease_until FROM sessions WHERE id = %s", (session_id,))
        (until,) = await cursor.fetchone()
    return until


async def pending_fails(session_id: str) -> list[dict[str, Any]]:
    """The payloads of ``session_id``'s ``fail`` commands not done, in the order they were written."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT payload FROM session_commands WHERE session_id = %s AND kind = 'fail' AND done_at IS NULL "
            "ORDER BY id",
            (session_id,),
        )
        return [dict(payload) for (payload,) in await cursor.fetchall()]


async def next_holder_executes_the_fail(world: SessionWorld, session_id: str, *, served: str | None = None) -> None:
    """The listener's ``fail`` left pending on ``session_id``, unexecuted; once its lease and that of ``served`` lapse,
    the holder taken of ``served`` (``session_id`` by default) executes it: one ``session.failed``."""
    assert await pending_fails(session_id) == [LISTENER_LOST]
    assert "session.failed" not in await world.event_names(session_id)
    await taken_by_the_next_holder(served or session_id, session_id)
    (failed,) = await world.until_event(session_id, "session.failed")
    assert failed.data == LISTENER_LOST
    assert await pending_fails(session_id) == []


async def commands_taken_by(session_id: str, kind: str) -> list[str | None]:
    """The token each ``kind`` command of ``session_id`` was taken by, in the order they were written."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT taken_by FROM session_commands WHERE session_id = %s AND kind = %s ORDER BY id", (session_id, kind)
        )
        return [taken_by for (taken_by,) in await cursor.fetchall()]


async def commands_taken_and_done(session_id: str, kind: str) -> list[tuple[bool, bool]]:
    """Each ``kind`` command of ``session_id`` as ``(taken, done)``, in the order they were written."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT taken_at IS NOT NULL, done_at IS NOT NULL FROM session_commands"
            " WHERE session_id = %s AND kind = %s ORDER BY id",
            (session_id, kind),
        )
        return [(bool(taken), bool(done)) for taken, done in await cursor.fetchall()]


async def command_payloads(session_id: str, kind: str) -> list[dict[str, Any]]:
    """The payload of each ``kind`` command of ``session_id``, in the order they were written."""
    async with skeleton_transaction() as conn:
        cursor = await conn.execute(
            "SELECT payload FROM session_commands WHERE session_id = %s AND kind = %s ORDER BY id", (session_id, kind)
        )
        return [dict(payload) for (payload,) in await cursor.fetchall()]


async def until_commands_done(world: SessionWorld, session_id: str, kind: str, *, count: int = 1) -> None:
    """Wait for ``session_id`` to have ``count`` or more ``kind`` commands, each done."""

    async def done() -> bool:
        commands = await commands_taken_and_done(session_id, kind)
        return len(commands) >= count and all(done for _, done in commands)

    await poll_until(done)


async def interaction_status(interaction_id: str) -> tuple[str | None, str | None]:
    """The status of ``interaction_id``'s held state and the cause of its withdrawn mark, each ``None`` where gone."""
    store = InteractionStore(interactions_settings().key_prefix)
    async with client_ctx(RedisClient, interactions_settings().redis) as r:
        state = await store.get_state(r, interaction_id)
        return None if state is None else state.status, await store.withdrawn_mark(r, interaction_id)


async def asks_stored(world: SessionWorld, session_id: str, *, count: int = 1) -> list[LoggedEvent]:
    """``session_id``'s ``ask`` events, ``count`` or more, once the machinery holds each.

    The raise logs an ask before it persists it, so an ask the log holds may not be answerable yet.
    """
    asked = await world.until_event(session_id, "ask", count=count)

    async def stored() -> bool:
        return all([await interaction_status(str(ask.data["ask_id"])) != (None, None) for ask in asked])

    await poll_until(stored)
    return asked


async def turn_row(session_id: str, number: int) -> RunRow:
    """Turn ``number``'s row of ``session_id`` in the runs index; the row is written."""
    row = await get_run_index_store().get(turn_run_id(session_id, number))
    assert row is not None
    return row


class LeavingReader(Request):
    """An attach's reader that leaves after its first live read."""

    def __init__(self) -> None:
        super().__init__({"type": "http"})
        self.reads = 0

    @override
    async def is_disconnected(self) -> bool:
        self.reads += 1
        return self.reads > 1


async def attached_frames(session_id: str, after: int = 0) -> list[dict[str, Any]]:
    """The frames an attach to ``session_id`` after ``after`` reads, decoded, its reader leaving after one live read."""
    record = await read_record(session_id)
    assert record is not None
    frames = [frame async for frame in attach_frames(LeavingReader(), record, after)]
    return [json.loads(frame.split("data: ", 1)[1]) for frame in frames if "data: " in frame]


#: Writes one bridge event in a test's place: the holder, the turn's own writer, the event and its data.
BridgeWriteThrough = Callable[[Holder, BridgeEventWriter, str, dict[str, Any]], Awaitable[None]]


def bridge_writes_through(monkeypatch: pytest.MonkeyPatch, through: BridgeWriteThrough) -> None:
    """Have every bridge write a turn makes go through ``through``, handed the turn's own writer of it: each event, and
    each call's end as its ``bridge.result``, whose writer writes the end whole."""
    event_writer = turns.bridge_event_writer
    end_writer = turns.bridge_end_writer

    def writer(holder: Holder, number: int, work_id: str | None) -> BridgeEventWriter:
        write = event_writer(holder, number, work_id)

        async def write_event(event: str, data: dict[str, Any]) -> None:
            await through(holder, write, event, data)

        return write_event

    def ender(holder: Holder, number: int, work_id: str | None) -> BridgeEndWriter:
        write_end = end_writer(holder, number, work_id)

        async def end(data: dict[str, Any], entries: list[dict[str, Any]]) -> None:
            async def write(event: str, written: dict[str, Any]) -> None:
                await write_end(written, entries)

            await through(holder, write, "bridge.result", data)

        return end

    monkeypatch.setattr(turns, "bridge_event_writer", writer)
    monkeypatch.setattr(turns, "bridge_end_writer", ender)


def deltas_published(monkeypatch: pytest.MonkeyPatch) -> list[LoggedEvent]:
    """Each live-only delta the holder publishes to the live stream from now on, in order, each still published."""
    published: list[LoggedEvent] = []
    publish = turns.publish_delta

    async def noted(event: LoggedEvent, newest_seq: int) -> None:
        published.append(event)
        await publish(event, newest_seq)

    monkeypatch.setattr(turns, "publish_delta", noted)
    return published


def holding_the_bridge_event(monkeypatch: pytest.MonkeyPatch, held_event: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold each bridge write of ``held_event``, once begun, until the second event returned is set; the first is set
    as it begins."""
    writing, written = asyncio.Event(), asyncio.Event()

    async def held(holder: Holder, write: BridgeEventWriter, event: str, data: dict[str, Any]) -> None:
        if event == held_event:
            writing.set()
            await park_until(written)
        await write(event, data)

    bridge_writes_through(monkeypatch, held)
    return writing, written


def holding_the_bridge_call(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold each ``bridge.call`` write as ``holding_the_bridge_event`` does."""
    return holding_the_bridge_event(monkeypatch, "bridge.call")


class _NoAsker:
    """The asker of a call that asks nothing: an ask through it is the test's failure."""

    session_id = "no-session"
    owner = "nobody"

    def __init__(self, call_id: str) -> None:
        self._call_id = call_id

    async def answered_conversation(self) -> None:
        return None

    async def ask(self, shape: AskShape, **_: Any) -> AskAnswer:
        raise AssertionError(f"call {self._call_id} asked through a bridge whose calls ask nothing")


def no_asker(call_id: str) -> SessionAsker:
    """The asker factory of a bridge whose calls ask nothing."""
    return _NoAsker(call_id)


def call_held_between[**P, R](
    entered: asyncio.Event, released: asyncio.Event, call: Callable[P, Awaitable[R]]
) -> Callable[P, CoroutineType[Any, Any, R]]:
    """``call`` held as it is entered: ``entered`` set, then ``released`` waited for before ``call`` runs."""

    async def held(*args: P.args, **kwargs: P.kwargs) -> R:
        entered.set()
        await park_until(released)
        return await call(*args, **kwargs)

    return held


def bridge_call_ended(holder: Holder, call_id: str, end: CallEnd) -> Callable[[], Awaitable[bool]]:
    """The wait's predicate: ``holder``'s bridge call ``call_id`` is held and has ended with ``end``."""

    async def ended() -> bool:
        call = holder.held.bridge_calls.get(call_id)
        return call is not None and call.ended_with == end

    return ended


def wrap_the_run_index_store[W](monkeypatch: pytest.MonkeyPatch, module: Any, wrapper: Callable[[Any], W]) -> W:
    """The runs index ``module`` reads, wrapped by ``wrapper`` and installed where ``module`` reads it: the wrap."""
    wrapped = wrapper(get_run_index_store())
    monkeypatch.setattr(module, "get_run_index_store", lambda: wrapped)
    return wrapped


def the_commands_stream_breaks(monkeypatch: pytest.MonkeyPatch) -> tuple[RuntimeError, Callable[[], None]]:
    """Have every holder listener's read of its commands stream raise from now on: the failure it raises, and the call
    that mends the read."""
    read = holder_module.read_stream
    broken = RuntimeError("the commands stream broke")

    async def read_broken(*args: Any) -> Any:
        raise broken

    def mended() -> None:
        monkeypatch.setattr(holder_module, "read_stream", read)

    monkeypatch.setattr(holder_module, "read_stream", read_broken)
    return broken, mended


def the_first_append_of_fails(monkeypatch: pytest.MonkeyPatch, named: str) -> RuntimeError:
    """Have the first event ``named`` the session's write appends raise a connection reset, every other append writing:
    the failure it raises."""
    append = SessionWrite.append
    gone = RuntimeError("database connection reset")
    failed: list[str] = []

    async def failing_once(
        self: SessionWrite,
        session_id: str,
        turn: int,
        event: str,
        data: Any,
        frame_id: str | None = None,
        *,
        work_id: str | None = None,
    ) -> Any:
        if event == named and not failed:
            failed.append(event)
            raise gone
        return await append(self, session_id, turn, event, data, frame_id, work_id=work_id)

    monkeypatch.setattr(SessionWrite, "append", failing_once)
    return gone


def fenced_writes_fail(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> None:
    """Have every fenced write of any hold raise ``failure`` as it opens."""

    def failing(token: str, fence_ids: tuple[str, ...]) -> NoReturn:
        raise failure

    monkeypatch.setattr(held_module, "fenced_write", failing)


def the_drain_s_next_read_sticks(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Have the next read of any holder's queue by its drain wait for good: the event set as that read begins."""
    read = holder_module.pending_commands
    stuck = asyncio.Event()

    async def read_stuck_once(read_id: str) -> Any:
        if not stuck.is_set():
            stuck.set()
            await asyncio.Event().wait()
        return await read(read_id)

    monkeypatch.setattr(holder_module, "pending_commands", read_stuck_once)
    return stuck


def before_the_release(monkeypatch: pytest.MonkeyPatch, act: Callable[[str], Awaitable[None]]) -> None:
    """Run ``act`` with the session's id once, as the first write that ends any hold's lease begins — a release's,
    after its drain read an empty queue and its streams' delete — before that write."""
    run_lease_ending_write = Holder.run_lease_ending_write
    acted: list[str] = []

    async def written_after_the_act(holder: Holder, ends_lease: Callable[[SessionWrite], Awaitable[bool]]) -> bool:
        if not acted:
            acted.append(holder.held.session_id)
            await act(holder.held.session_id)
        return await run_lease_ending_write(holder, ends_lease)

    monkeypatch.setattr(Holder, "run_lease_ending_write", written_after_the_act)


def release_outcomes(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """What each release of any hold returned, in order: ``True`` released, ``False`` kept."""
    release = holder_module.release_hold
    outcomes: list[bool] = []

    async def noted(write: SessionWrite, session_id: str, token: str) -> bool:
        released = await release(write, session_id, token)
        outcomes.append(released)
        return released

    monkeypatch.setattr(holder_module, "release_hold", noted)
    return outcomes


def worker_stop_lines(caplog: pytest.LogCaptureFixture, session_id: str) -> list[tuple[int, str]]:
    """The lines of ``session_id``'s holder on its worker's stop: the stop read, and the task ended past the bound."""
    return [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith(f"session {session_id}: its worker stops")
        or record.getMessage().startswith(f"session {session_id}: its holder still held past")
    ]


def log_lines_naming(caplog: pytest.LogCaptureFixture, text: str) -> list[tuple[int, str]]:
    """Every line naming ``text``, with its level."""
    return [(record.levelno, record.getMessage()) for record in caplog.records if text in record.getMessage()]


def lease_lost_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Every line naming a lease that is no longer this holder's, with its level."""
    return log_lines_naming(caplog, "is no longer this holder's")


def later_failure_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Every line naming a failure met after the hold had already ended on another."""
    return [message for _, message in log_lines_naming(caplog, "a later failure")]


def tai42_log_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """Every line a ``tai42`` logger wrote, with its level."""
    return [(record.levelno, record.getMessage()) for record in caplog.records if record.name.startswith("tai42")]


def cancelled_while_ending(caplog: pytest.LogCaptureFixture, session_id: str) -> list[logging.LogRecord]:
    """The error records of ``session_id``'s holder naming the failure a cancel kept ``run`` from raising."""
    return [
        record
        for record in caplog.records
        if record.getMessage() == f"session {session_id}: its holder was cancelled while ending on its failure"
    ]


@dataclass
class SentReplies:
    """The replies the holders of ``session_id`` sent to an address, in order.

    Each send is kept with the ``(taken, done)`` of the session's input and engine turn commands as they stood at it.
    ``fail_next`` has the next send raise it once, as a lost worker's send that never went.
    """

    session_id: str = ""
    sent: list[SessionReply] = field(default_factory=list[SessionReply])
    command_states: list[list[tuple[bool, bool]]] = field(default_factory=list[list[tuple[bool, bool]]])
    fail_next: BaseException | None = None


@pytest.fixture
def replies(monkeypatch: pytest.MonkeyPatch) -> SentReplies:
    """The holders' sends to an address recorded instead of sent, each with the input commands' states at the send."""
    recorded = SentReplies()

    async def send(reply: SessionReply) -> None:
        if recorded.fail_next is not None:
            failure, recorded.fail_next = recorded.fail_next, None
            raise failure
        recorded.sent.append(reply)
        commands = [
            *await commands_taken_and_done(recorded.session_id, "input"),
            *await commands_taken_and_done(recorded.session_id, "engine_turn"),
        ]
        recorded.command_states.append(commands)

    monkeypatch.setattr(address_reply, "_sender", send)
    return recorded


@pytest.fixture(scope="session")
def worlds_database() -> Iterator[str]:
    """The name of a Postgres database this test process's worlds alone use, dropped at the process's end.

    Every world acts as the deployment principal, whose open sessions count against one limit across the database.
    """
    require_real_pg("the session actor's real stores")
    require_real_redis("the session actor's real stores")
    reset_all_settings()
    server_dsn = database_settings("default").pg_dsn
    name = f"tai42_sessions_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(server_dsn, autocommit=True) as server:
        server.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield name
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as server:
            server.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
async def world(
    monkeypatch: pytest.MonkeyPatch,
    ledger_redis: object,
    open_reach: None,
    worlds_database: str,
    process_app_with_empty_manifest: TaiMCP,
) -> AsyncIterator[SessionWorld]:
    require_real_pg("the session actor's real stores")
    monkeypatch.setenv("TAI_DATABASE_DEFAULT_PG_DB", worlds_database)
    monkeypatch.setenv("TAI_SESSIONS_REDIS_URL", require_real_redis("the session actor's real stores"))
    monkeypatch.setenv("ACCESS_CONTROL_ENABLE", "false")
    monkeypatch.setenv("TAI_SESSIONS_STREAM_BLOCK_SECONDS", "0.2")
    monkeypatch.setenv("TAI_SESSIONS_STOP_SECONDS", "2")
    reset_all_settings()
    await apply_platform_chains()
    app = process_app_with_empty_manifest
    # The world is a serving worker: its holders run on the test's loop, as a serving process's do on its serving loop.
    app.bind_serving_loop()
    monkeypatch.setattr(app._serving_core, "_ownership_registry", OwnershipRegistry())
    register_platform_owned_kinds()
    try:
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
        world = SessionWorld(kind=kind, sandbox=sandbox, agent=agent)
        monkeypatch.setattr(route_turn, "_hooks", world.route_turns)

        async def applied(
            bound: BoundInput, app: object, value: JsonValue, *, input_id: str, answers_reply: bool
        ) -> None:
            await world.route_turns.apply(bound, value, input_id, answers_reply)

        monkeypatch.setattr(BoundInput, "apply_updates", applied)
        with execution_identity_scope(DEPLOYMENT_IDENTITY):
            yield world
        await stop_holders()
        agents = [agent, *world.naming_agents]
        async with skeleton_transaction() as conn:
            await conn.execute(
                "DELETE FROM run_index WHERE session_id IN (SELECT id FROM sessions WHERE agent = ANY(%s))", (agents,)
            )
            await conn.execute("DELETE FROM sessions WHERE agent = ANY(%s)", (agents,))
            await conn.execute("DELETE FROM sandbox_profiles WHERE name = ANY(%s)", (world.profiles,))
    finally:
        app.unbind_serving_loop()
    reset_kind_registry()


__all__ = [
    "DESTROY_FAILURE",
    "ENGINE_ORIGIN",
    "LISTENER_LOST",
    "SESSIONS_DOOR",
    "SKELETON_COMPONENT",
    "BridgeWriteThrough",
    "RecordedRouteTurn",
    "RecordedRouteTurns",
    "SentReplies",
    "SessionWorld",
    "attached_frames",
    "before_the_release",
    "bridge_writes_through",
    "cancelled_while_ending",
    "commands_taken_and_done",
    "commands_taken_by",
    "conversations_on_the_real_redis",
    "deltas_published",
    "ended_hold",
    "engine_turn_left_by_a_lost_holder",
    "fenced_writes_fail",
    "held_session",
    "hold_ended",
    "holder_failures",
    "holder_lost",
    "holding_the_bridge_call",
    "holding_the_bridge_event",
    "holding_until",
    "input_pending",
    "lease_lapsed",
    "lease_lost_lines",
    "lease_until",
    "listener_fails",
    "listener_released",
    "listener_written",
    "moment_past",
    "next_holder_executes_the_fail",
    "notifications_on_the_real_redis",
    "owner_notices",
    "pending_fails",
    "raised_after_failure",
    "release_outcomes",
    "removed_by_the_retention",
    "resolved_connection",
    "running_turn",
    "taken_by_another_worker",
    "taken_by_the_next_holder",
    "the_commands_stream_breaks",
    "the_drain_s_next_read_sticks",
    "turn_held_open",
    "turn_row",
    "walked",
    "worker_stop_lines",
]
