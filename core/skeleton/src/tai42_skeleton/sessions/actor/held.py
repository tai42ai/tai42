"""What a holder keeps of the session it holds: its token, the kind, the pinned template, the engine's state.

Nothing here is the only copy of a fact: the record, the log and the commands are Postgres, the
compute is the ledger's. ``engine_up`` is the holder's own fact, read from ``kind.attach`` at a take.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from tai42_contract.agent_kinds import AgentKind
from tai42_contract.monitoring import TokenUsage
from tai42_contract.sandbox import SandboxSession
from tai42_contract.sessions import AgentTemplate, SessionRecord

from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.writes import SessionWrite, fenced_write

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.bridge import InFlightCall


@dataclass(frozen=True, slots=True)
class TurnBind:
    """What a turn's acts run under: its door, its bound identity and the tool reach that identity has."""

    door: str
    identity: Any
    reach: list[str]


@dataclass
class RunningTurn:
    """The turn the holder runs: its number, its input (``None`` for an engine's), its row, its task."""

    number: int
    command_id: int
    input_id: str | None
    door: str
    principal: str
    key: str | None
    run_id: str
    started_at: datetime
    task: asyncio.Task[None] | None = None
    stopped: bool = False
    bridge_calls: dict[str, InFlightCall] = field(default_factory=dict)
    usage: TokenUsage | None = None


@dataclass
class HeldSession:
    """One session as its holder holds it.

    ``partner_ids`` names the session a fork of this one opens while the fork runs; ``held_under``
    names, on that fork-opened session, the source whose hold this one is a part of. ``engine_epoch``
    moves at every start or end of the engine and every wake of the compute by this holder.
    """

    session_id: str
    token: str
    kind: AgentKind
    template: AgentTemplate
    record: SessionRecord
    sandbox: SandboxSession | None = None
    _engine_up: bool = False
    engine_epoch: int = 0
    turn: RunningTurn | None = None
    partner_ids: tuple[str, ...] = ()
    held_under: str | None = None
    credentials: dict[str, Any] = field(default_factory=dict)
    credential_record: list[dict[str, Any]] = field(default_factory=list)
    credentials_due: datetime | None = None
    turn_binds: dict[int, TurnBind] = field(default_factory=dict)
    step_ending: Callable[[SessionWrite], Awaitable[None]] | None = None
    failed_by_kind: bool = False

    @property
    def engine_up(self) -> bool:
        """Whether the engine is up under this holder."""
        return self._engine_up

    @engine_up.setter
    def engine_up(self, up: bool) -> None:
        if up != self._engine_up:
            self.engine_epoch += 1
        self._engine_up = up

    def compute_woken(self) -> None:
        """Mark that this holder brought the compute up: an engine event written before belongs to no engine now."""
        self.engine_epoch += 1

    @property
    def fence_ids(self) -> tuple[str, ...]:
        """The sessions whose leases fence this holder's writes, a fork's source always first."""
        if self.held_under is not None:
            return (self.held_under, self.session_id)
        return (self.session_id, *self.partner_ids)

    def fenced(self) -> Any:
        """A write fenced by this holder's lease on the session, and on the other session of a fork it runs."""
        return fenced_write(self.token, self.fence_ids)

    async def reread(self, write: SessionWrite | None = None) -> SessionRecord:
        """Read the record again, in ``write``'s transaction where one is given."""
        if write is not None:
            self.record = await write.record(self.session_id)
            return self.record
        record = await read_record(self.session_id)
        if record is None:
            raise LookupError(f"session {self.session_id} does not exist")
        self.record = record
        return record


__all__ = ["HeldSession", "RunningTurn", "TurnBind"]
