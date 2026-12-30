"""The tool registry, the schedule store and the settings the ``backend_*`` surface tests run over."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleOwnership,
    ScheduleRecord,
    ScheduleRowError,
    StoredSchedule,
)
from tai42_contract.conversation_target import ConversationTargetKind
from tai42_contract.ownership import (
    SHAREE_ACTS,
    OwnedKind,
    OwnedKindRegistration,
    OwnedRecord,
    OwnershipAct,
    RecordDisabledError,
    RecordOutOfReachError,
    UpsertDecision,
)

from tai42_kit.backend import error_written_since_read, rekeyed_kwargs
from tai42_kit.backend.settings import BackendDispatchSettings
from tai42_kit.utils.schedule_subject import SCHEDULE_TARGET_KIND_ARG

#: The tool-name argument the fake backend's stored job kwargs carry the fired tool under.
TOOL_ARG = "backend_tool_name"

#: The backend package the fake surface is registered as.
OWNER = "tai42_backend_fake"

#: The principal acting in a surface test, and the owner of every schedule it seeds by default.
ACTING = "alice"

#: A private, enabled schedule's ownership, owned by :data:`ACTING`.
OWNERSHIP = ScheduleOwnership(owner=ACTING, visibility="private", enabled=True, shared_with=None)


@dataclass
class RegisteredTool:
    func: Callable[..., Any]
    tags: set[str]
    module: str


class SurfaceTools:
    """Records each tool as registered: its function, its tags, the module it names at that moment."""

    def __init__(self) -> None:
        self.registered: dict[str, RegisteredTool] = {}

    def tool(self, *, tags: set[str]) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(func: Callable[..., Any]) -> Callable[..., Any]:
            self.registered[func.__name__] = RegisteredTool(func, set(tags), func.__module__)
            return func

        return register

    def __getitem__(self, name: str) -> Callable[..., Any]:
        return self.registered[name].func


class SurfaceOwnership:
    """The ``app.ownership`` a surface test binds: the one check's owner and sharee rows for :attr:`acting`.

    Every owner's write and upsert is recorded in :attr:`writes` by the owner whose standing it holds, and every
    hold of a record in :attr:`holds` by its kind's key and its name. A share
    asked is recorded in :attr:`shares` and refused with :attr:`share_refusal` where one is set.
    """

    def __init__(self) -> None:
        self.acting = ACTING
        self.registered: list[OwnedKindRegistration] = []
        self.writes: list[str | None] = []
        self.holds: list[tuple[str, str]] = []
        self.shares: list[Sequence[str] | Literal["*"] | None] = []
        self.share_refusal: Exception | None = None

    def register(self, registration: OwnedKindRegistration) -> None:
        self.registered.append(registration)

    def _reaches_as_sharee(self, record: OwnedRecord, act: OwnershipAct) -> bool:
        return act in SHAREE_ACTS and record.is_shared_with(self.acting)

    async def check(self, record: OwnedRecord, act: OwnershipAct, *, name: str) -> None:
        if record.owner == self.acting:
            if act is OwnershipAct.USE and not record.enabled:
                raise RecordDisabledError(record.ownership_kind, name)
            return
        if not self._reaches_as_sharee(record, act):
            raise RecordOutOfReachError(record.ownership_kind, name)
        if not record.enabled:
            raise RecordDisabledError(record.ownership_kind, name)

    async def check_share_with(self, share_with: Sequence[str] | Literal["*"] | None) -> None:
        self.shares.append(share_with)
        if self.share_refusal is not None:
            raise self.share_refusal

    async def in_reach[K, R: OwnedRecord](self, keyed: Iterable[tuple[K, R]]) -> list[tuple[K, R]]:
        return [
            (key, record)
            for key, record in keyed
            if record.owner == self.acting or (record.enabled and record.is_shared_with(self.acting))
        ]

    @asynccontextmanager
    async def record_held(self, kind: OwnedKind, name: str) -> AsyncIterator[None]:
        self.holds.append((kind.key, name))
        yield

    @asynccontextmanager
    async def owners_write[R: OwnedRecord](
        self, kind: OwnedKind, name: str, act: OwnershipAct, *, read: Callable[[], Awaitable[R]]
    ) -> AsyncIterator[R]:
        record = await read()
        await self.check(record, act, name=name)
        self.writes.append(record.owner)
        yield record

    @asynccontextmanager
    async def owners_upsert[R: OwnedRecord](
        self, kind: OwnedKind, name: str, *, read: Callable[[], Awaitable[R | None]]
    ) -> AsyncIterator[UpsertDecision[R]]:
        record = await read()
        if record is not None:
            await self.check(record, OwnershipAct.EDIT, name=name)
        owner = self.acting if record is None else record.owner
        self.writes.append(owner)
        yield UpsertDecision(owner=owner, record=record)


class SurfaceMedia:
    """The ``app.media`` a surface test binds: each letting go recorded in :attr:`let_go`, with how its block ended."""

    def __init__(self) -> None:
        self.let_go: list[tuple[str, str, list[str], list[str], str]] = []

    @asynccontextmanager
    async def record_media_let_go(
        self, record_kind: str, record_name: str, held: Sequence[str], named: Sequence[str]
    ) -> AsyncIterator[None]:
        ended = "kept"
        try:
            yield
            ended = "let go"
        finally:
            self.let_go.append((record_kind, record_name, list(held), list(named), ended))


class SurfaceApp:
    """The ``tai42_app`` target a surface test binds: a tool registry, the ownership facet and the media facet."""

    def __init__(self) -> None:
        self.tools = SurfaceTools()
        self.ownership = SurfaceOwnership()
        self.media = SurfaceMedia()


def surface_settings() -> BackendDispatchSettings:
    """The fake backend's settings: its stored job kwargs carry the fired tool under :data:`TOOL_ARG`."""
    return BackendDispatchSettings(tool_name_arg=TOOL_ARG)


@dataclass
class FakeStore:
    """An in-memory schedule store with the capabilities a test declares."""

    holds_paused: bool = True
    fires_relative: bool = False
    schedules: dict[str, StoredSchedule] = field(default_factory=dict)
    ran: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    writes: list[ScheduleRecord] = field(default_factory=list)
    fire_error_writes: list[str] = field(default_factory=list)
    fire_outcome_reads: list[tuple[str, ScheduleRowError | None]] = field(default_factory=list)
    refused_name: str | None = None
    fail_write: str | None = None
    fail_delete: str | None = None
    vanish_on_update: bool = False
    vanish_after_update: bool = False

    def seed(
        self,
        name: str,
        *,
        target_kind: ConversationTargetKind = "tool",
        target_name: str = "sample_tool",
        args: list[Any] | None = None,
        cadence: IntervalCadence | CrontabCadence | None = None,
        paused: bool = False,
        next_run_at_ts: float | None = 100.0,
        ownership: ScheduleOwnership = OWNERSHIP,
        **kwargs: Any,
    ) -> StoredSchedule:
        stored = StoredSchedule(
            name=name,
            args=[1] if args is None else args,
            kwargs={TOOL_ARG: target_name, SCHEDULE_TARGET_KIND_ARG: target_kind, **kwargs},
            cadence=cadence or IntervalCadence(every=60),
            paused=paused,
            ownership=ownership,
            next_run_at_ts=next_run_at_ts,
        )
        self.schedules[name] = stored
        return stored

    def check_name(self, name: str) -> None:
        if name == self.refused_name:
            raise ValueError("a name holds no space")

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        if isinstance(cadence, IntervalCadence) and cadence.relative and not self.fires_relative:
            raise ValueError("relative interval schedules (relative=True) are not supported")

    async def write(self, record: ScheduleRecord) -> None:
        if record.name == self.fail_write:
            raise RuntimeError(f"write of {record.name} failed")
        self.writes.append(record)
        self.seed(
            record.name,
            target_kind=record.target_kind,
            target_name=record.target_name,
            args=record.args,
            cadence=record.cadence,
            paused=record.paused,
            next_run_at_ts=None,
            ownership=record.ownership,
            **record.kwargs,
        )

    async def exists(self, name: str) -> bool:
        return name in self.schedules

    async def read(self, name: str) -> StoredSchedule | None:
        self.reads.append(name)
        return self.schedules.get(name)

    async def read_all(self) -> list[StoredSchedule]:
        return list(self.schedules.values())

    async def delete(self, name: str) -> bool:
        if name == self.fail_delete:
            raise RuntimeError(f"delete of {name} failed")
        return self.schedules.pop(name, None) is not None

    async def set_paused(self, name: str, paused: bool) -> bool:
        stored = self.schedules.get(name)
        if stored is None:
            return False
        self.schedules[name] = stored.model_copy(update={"paused": paused})
        return True

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        stored = self.schedules.get(name)
        if stored is None:
            return False
        self.schedules[name] = stored.model_copy(
            update={"ownership": record.stored_ownership(), "kwargs": rekeyed_kwargs(stored.kwargs, record)}
        )
        return True

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        self.fire_error_writes.append(name)
        stored = self.schedules.get(name)
        if stored is None:
            return False
        self.schedules[name] = stored.model_copy(update={"error": error})
        return True

    async def set_fire_outcome(
        self, name: str, outcome: ScheduleRowError | None, *, read: ScheduleRowError | None
    ) -> bool:
        self.fire_outcome_reads.append((name, read))
        stored = self.schedules.get(name)
        if stored is not None and error_written_since_read(stored.error, read):
            return True
        return await self.set_fire_error(name, outcome)

    async def run_now(self, name: str) -> bool:
        if name not in self.schedules:
            return False
        self.ran.append(name)
        return True

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        if self.vanish_on_update:
            self.schedules.pop(name, None)
            return False
        stored = self.schedules[name]
        changes: dict[str, Any] = {}
        if cadence is not None:
            changes["cadence"] = cadence
        changes["next_run_at_ts"] = next_run_at_ts if next_run_at_ts is not None else 500.0
        self.schedules[name] = stored.model_copy(update=changes)
        if self.vanish_after_update:
            del self.schedules[name]
        return True
