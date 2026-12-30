"""The session record as its readers receive it, read-only."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from tai42_contract.ownership import KindNoun, OwnedKind, OwnedRecord, OwnershipLevel
from tai42_contract.sandbox.models import SandboxNetwork

#: The session as an owned kind, a personal thing.
SESSION_KIND: Final = OwnedKind(
    level=OwnershipLevel.PERSONAL, key="sessions", feature="sessions", noun=KindNoun(one="session", many="sessions")
)

#: A session's own state; whether its compute is up is the sandbox ledger's.
SessionState = Literal["opening", "idle", "running", "waiting", "failed", "expired", "closing", "closed"]

#: Why a session's deadline is where it is.
ExpiryCause = Literal["lifetime", "kind_state", "account_ended"]


#: The kinds of record whose fire opens a session.
SessionOriginKind = Literal["route", "schedule", "hook"]


class SessionOriginRecord(BaseModel):
    """The record whose fire opened a session: its kind and its name."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SessionOriginKind
    name: str


class SessionOrigin(BaseModel):
    """The record whose fire opened a session and the key it opened it for."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record: SessionOriginRecord
    key: str


class ForkedFrom(BaseModel):
    """The session a fork read and the turn its point is before; ``turn`` ``None`` for the conversation as it stood."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session: str
    turn: int | None


class SessionRecord(OwnedRecord):
    """One session's record; ``visibility`` is ``private`` and ``enabled`` ``true`` for its whole life.

    ``started_builds`` holds the versions whose builds started since ``built_version`` was last set, oldest first.
    ``open_work`` maps each open work id to the number of the turn that started it.
    ``sandbox_profile`` names the profile the session was opened or forked under; ``network``, ``cpu``,
    ``memory_mb``, ``disk_class`` and ``idle_seconds`` are fixed from it then. ``cpu``, ``memory_mb`` and
    ``disk_class`` ``None`` are the sandbox provider's own defaults.
    """

    model_config = ConfigDict(frozen=True)

    ownership_kind: ClassVar[OwnedKind] = SESSION_KIND

    id: str
    key: str | None
    origin: SessionOrigin | None
    forked_from: ForkedFrom | None
    agent: str
    agent_version: int = Field(ge=1)
    built_version: int | None
    started_builds: list[int]
    kind: str
    state: SessionState
    keep_running: bool
    sandbox_profile: str
    network: SandboxNetwork
    cpu: float | None
    memory_mb: int | None
    disk_class: str | None
    idle_seconds: int = Field(gt=0)
    sandbox_session_id: str | None
    opened_at: datetime
    last_turn_at: datetime | None
    last_work_at: datetime | None
    last_files_at: datetime | None
    closed_at: datetime | None
    expires_at: datetime
    expiry_cause: ExpiryCause
    kind_state_until: datetime | None
    removal_at: datetime | None
    open_work: dict[str, int]
    holder: str | None
    lease_until: datetime | None


__all__ = [
    "SESSION_KIND",
    "ExpiryCause",
    "ForkedFrom",
    "SessionOrigin",
    "SessionOriginKind",
    "SessionOriginRecord",
    "SessionRecord",
    "SessionState",
]
