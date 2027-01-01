"""What a holder keeps of the session it holds: its token, the kind, the pinned template, the engine's state.

Nothing here is the only copy of a fact: the record, the log and the commands are Postgres, the
compute is the ledger's. ``engine_up`` is the holder's own fact, read from ``kind.attach`` at a take, made true by
the kind's ``start`` and false by its ``shutdown``, by the compute's sleep, end or bringing up, and by the kind's report
of its engine's end.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from tai42_contract.agent_kinds import AgentKind, AskOutcome, ConnectionEntry, WithdrawCause
from tai42_contract.monitoring import TokenUsage
from tai42_contract.sandbox import SandboxSession
from tai42_contract.sessions import AgentTemplate, SessionRecord
from tai42_contract.tools import RetryLevel

from tai42_skeleton.sessions.act_refusals import LeftToNextHolderError
from tai42_skeleton.sessions.store import read_record
from tai42_skeleton.sessions.writes import SessionWrite, fenced_write

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.bridge import InFlightCall
    from tai42_skeleton.sessions.actor.engine_step import EngineStep
    from tai42_skeleton.sessions.input_binding import BoundInput

logger = logging.getLogger(__name__)

#: A kind member that brings the engine up or down, or reads whether it is up, in flight under the holder.
EngineCall = Literal["start", "shutdown", "attach"]


class HoldEndedError(LeftToNextHolderError):
    """A write or an act through a hold that has ended: the holder writes and acts on nothing more of the session."""

    def __init__(self, session_id: str) -> None:
        """Name the session whose hold has ended."""
        super().__init__(f"the hold on session {session_id} has ended")
        self.session_id = session_id


class WorkerStoppedError(Exception):
    """The holder read its worker's stop: it ends its hold as a fence that changed no row ends it."""

    def __init__(self, session_id: str) -> None:
        """Name the session whose holder read the stop."""
        super().__init__(f"the worker holding session {session_id} stops")
        self.session_id = session_id


@dataclass(frozen=True, slots=True)
class TurnAddress:
    """The address of a conversation route a turn answers to: ``engine`` where the turn's engine opened it.

    ``message_id`` names the route's record of the message an input's turn answers; an engine's turn answers none.
    ``inbound_kind`` is that input's kind, ``message`` for an engine's turn.
    """

    route: str
    address: str
    inbound_kind: Literal["message", "event"]
    engine: bool = False
    message_id: str | None = None


@dataclass(frozen=True, slots=True)
class TurnBind:
    """What a turn's acts run under: its door, its bound identity, the tool reach that identity has, its tools' retry.

    ``retry`` is the agent's own choice, which every tool call of the turn is made at.
    """

    door: str
    identity: Any
    reach: list[str]
    retry: RetryLevel


@dataclass
class RunningTurn:
    """The turn the holder runs: its number, its input (``None`` for an engine's), its row, its task.

    ``task`` reads an input's events and ends the turn; an engine's turn has none, and neither has an
    input's whose attachments failed before its task, both ended on the caller's stack. ``failure`` is
    what the turn's run or end raised, for either; ``ended`` is set at the end's settlement either way.
    ``stop_cause`` is why a stop withdraws the turn's pending asks, and ``ended_cause`` the cause its ``turn.ended``
    names, where one does. ``stopped_before_kind`` is set where the turn's stop reached it before its kind ran on its
    input, whose route's message is then owed to the next turn. ``address`` is the address the turn answers to, ``None``
    for none; ``answered`` whether a final of its own was sent there. ``engine_gone_message`` is the message of the
    kind's report of its engine's end during the turn, the turn's end writing it. ``events_ended`` is set once the
    turn's events ended and its end began: no stop step runs on it then. ``end_writing`` is set as the end write takes
    the hold's writes lock, before it reads the turn's end, a later report being one between turns.
    ``origin_kind_unnamed`` is whether an engine turn's ``turn.started`` carries no origin kind, and
    ``ended_origin_kind`` the kind its end then names, written on its ``turn.ended``. ``bound`` is the input bound to
    the state binding the turn runs under, its updates the turn's end's; ``None`` for a turn under none. ``failed_by``
    is the text of the newest ``error`` written under the turn that fails it, the kind's or the platform's, ``None`` for
    a turn that has not failed.
    """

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
    stop_cause: WithdrawCause = "stopped"
    ended_cause: str | None = None
    stopped_before_kind: bool = False
    usage: TokenUsage | None = None
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    failure: BaseException | None = None
    address: TurnAddress | None = None
    answered: bool = False
    bound: BoundInput | None = None
    engine_gone_message: str | None = None
    events_ended: bool = False
    end_writing: bool = False
    origin_kind_unnamed: bool = False
    ended_origin_kind: str | None = None
    failed_by: str | None = None

    async def until_ended(self) -> None:
        """Return once the turn is settled; raise its ``failure``."""
        if self.task is not None:
            await self.task
        else:
            await self.ended.wait()
        if self.failure is not None:
            raise self.failure


@dataclass
class Hold:
    """One holder's hold on what it holds: who holds, whether the hold has ended, and the acts in flight through it.

    It ends when released, stopped by a fence that changed no row, by its worker's stop, or on a failure of the hold's
    work. ``failure`` is what it ended on first, a stop included; ``None`` where it was released or cancelled.
    ``wake`` is its holder's signal: the drain waits on it. ``stop_told`` is set when the worker stops; the holder reads
    it where it reads the queue. A fork-opened session's view shares its source's hold while the fork runs.

    Its writes and its lease's end never run at once: every fenced write of the hold runs in the hold's writes lock,
    and the hold ends in the lock acquisition of the write that ended its lease, once that write committed. A
    fork-opened view's hold becomes its own in that lock of the hold it leaves.
    """

    token: str
    stop_told: bool = False
    failure: BaseException | None = None
    wake: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False, compare=False)
    _ended: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False, compare=False)
    _writes: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False, compare=False)
    _acts_in_flight: int = field(default=0, init=False, repr=False, compare=False)
    _acts_done: asyncio.Future[None] | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def ended(self) -> bool:
        """Whether the hold has ended."""
        return self._ended.is_set()

    def end(self) -> None:
        """End the hold; it never holds again."""
        self._ended.set()

    async def until_ended(self) -> None:
        """Return once the hold has ended."""
        await self._ended.wait()

    def begin_act(self) -> None:
        """Record one more act in flight through the hold."""
        self._acts_in_flight += 1

    def end_act(self) -> None:
        """Record the end of an act in flight, settling ``acts_done`` at the last one's."""
        self._acts_in_flight -= 1
        if self._acts_in_flight == 0 and self._acts_done is not None and not self._acts_done.done():
            self._acts_done.set_result(None)

    def acts_done(self) -> asyncio.Future[None]:
        """A future settled once no act begun through the hold is in flight.

        Taken once the hold has ended, when no act begins any more, it settles at the last act's end.
        """
        if self._acts_done is None:
            self._acts_done = asyncio.get_running_loop().create_future()
        if self._acts_in_flight == 0 and not self._acts_done.done():
            self._acts_done.set_result(None)
        return self._acts_done


@dataclass
class _LockedWrite:
    """A fenced write in its hold's writes lock; ``ends_the_hold`` ends the hold once the write committed."""

    write: SessionWrite
    ends_the_hold: bool = False


class _HeldTemplate:
    """The template of a held session, set to ``None`` where its agent is gone; a read of it raises there."""

    def __get__(self, held: HeldSession | None, owner: type[HeldSession]) -> AgentTemplate:
        if held is None:
            # A dataclass reads its fields' defaults on the class: this one has none.
            raise AttributeError("template")
        if held._template is None:
            raise LookupError(f"session {held.session_id} is held without its agent's template")
        return held._template

    def __set__(self, held: HeldSession, template: AgentTemplate | None) -> None:
        held._template = template


# No generated repr: it would read the template, which raises where there is none.
@dataclass(repr=False)
class HeldSession:
    """One session as its holder holds it.

    ``template`` is ``None`` at the hold of a session that has ended and whose agent is gone; its read then raises.
    ``bridge_calls`` holds every bridge call of this hold from its presentation to its task's end, by its ``call_id``,
    and the running turn's conversion of its files while it runs.
    ``partner_ids`` names the session a fork of this one opens while the fork runs; ``held_under``
    names, on that fork-opened session, the source whose hold this one is a part of. ``engine_epoch``
    moves at every change of ``engine_up``: a take's attach finding the engine up, a start or end of the engine, or a
    wake of the compute with it up.
    ``hold`` is the hold this session is held under, the source's while a fork of it opens this one. ``compute_to_end``
    is set by the failure's write — a failure this holder wrote whose compute is still to be ended — and cleared by the
    drain once it ended that compute. ``ask_waiters`` holds, by ask id, the future each bridge call's pending ask is
    waited on through, until the ask's end is handed to it. ``engine_found_gone`` is set by the kind's report of its
    engine's end, inside or between turns, and by a take-over that wrote a ``worker lost`` end or an engine's loss, and
    cleared once the one rule decided the engine after it; any start or end of the engine clears it.
    ``engine_gone_at_attach`` is the message of the kind's first report of its engine's end during ``attach``, read by
    the take-over at the member's return.
    ``engine_step`` is the step whose next kind call needs the engine up, from its command's execution to that call,
    while it runs.
    """

    session_id: str
    hold: Hold
    kind: AgentKind
    record: SessionRecord
    template: _HeldTemplate = _HeldTemplate()
    sandbox: SandboxSession | None = None
    _engine_up: bool = False
    engine_epoch: int = 0
    turn: RunningTurn | None = None
    bridge_calls: dict[str, InFlightCall] = field(default_factory=dict)
    partner_ids: tuple[str, ...] = ()
    held_under: str | None = None
    credentials: dict[str, Any] = field(default_factory=dict)
    connection_entries: Sequence[ConnectionEntry] = ()
    credential_record: list[dict[str, Any]] = field(default_factory=list)
    credentials_due: datetime | None = None
    turn_binds: dict[int, TurnBind] = field(default_factory=dict)
    compute_to_end: bool = False
    ask_waiters: dict[str, asyncio.Future[AskOutcome]] = field(default_factory=dict)
    engine_call: EngineCall | None = None
    engine_found_gone: bool = False
    engine_gone_at_attach: str | None = None
    engine_step: EngineStep | None = None
    _hold_moved: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False, compare=False)
    _template: AgentTemplate | None = field(init=False, repr=False, compare=False)

    @property
    def token(self) -> str:
        """The token of the hold this session is held under."""
        return self.hold.token

    @property
    def engine_up(self) -> bool:
        """Whether the engine is up under this holder."""
        return self._engine_up

    @engine_up.setter
    def engine_up(self, up: bool) -> None:
        if up != self._engine_up:
            self.engine_epoch += 1
        self._engine_up = up
        self.engine_found_gone = False

    @contextmanager
    def engine_call_in_flight(self, call: EngineCall) -> Iterator[None]:
        """Mark ``engine_call``, the kind's ``start``, ``shutdown`` or ``attach`` in flight, for the block's span."""
        self.engine_call = call
        try:
            yield
        finally:
            self.engine_call = None

    def held_turn(self) -> RunningTurn | None:
        """The turn the holder holds: the one it runs, else the one its engine step's ``turn.started`` opened."""
        if self.turn is not None:
            return self.turn
        return None if self.engine_step is None else self.engine_step.turn

    def turn_before_its_end(self) -> RunningTurn | None:
        """The turn the holder holds whose end is not being written.

        Read inside a fenced write, it holds for that write: a turn's end is written in the same lock.
        """
        turn = self.held_turn()
        return None if turn is None or turn.end_writing else turn

    def turn_with_events_running(self) -> RunningTurn | None:
        """The turn the holder holds whose events have not ended: for the kind it runs or waits until then."""
        turn = self.held_turn()
        return None if turn is None or turn.events_ended else turn

    def running_engine_turn(self, number: int) -> RunningTurn | None:
        """The engine turn ``number`` the holder holds whose events have not ended, ``None`` where there is none."""
        turn = self.turn_with_events_running()
        return turn if turn is not None and turn.number == number and turn.input_id is None else None

    @property
    def fence_ids(self) -> tuple[str, ...]:
        """The sessions whose leases fence this holder's writes, a fork's source always first."""
        if self.held_under is not None:
            return (self.held_under, self.session_id)
        return (self.session_id, *self.partner_ids)

    def require_hold(self) -> None:
        """Refuse an act once the hold has ended.

        The hold is the fork's source's where this session is held as a part of it.
        """
        if self.hold.ended:
            raise HoldEndedError(self.session_id)

    async def until_hold_ended(self) -> None:
        """Return once the hold this session is held under has ended.

        A fork-opened view's wait follows the view to the hold of its own it takes.
        """
        while not self.hold.ended:
            ended = asyncio.ensure_future(self.hold.until_ended())
            moved = asyncio.ensure_future(self._hold_moved.wait())
            try:
                await asyncio.wait({ended, moved}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                ended.cancel()
                moved.cancel()

    def read_stop(self) -> None:
        """Raise ``WorkerStoppedError`` where the worker holding this session was told to stop."""
        if self.hold.stop_told:
            raise WorkerStoppedError(self.session_id)

    @asynccontextmanager
    async def acting(self) -> AsyncIterator[None]:
        """One act through the hold: an ended hold begins none, and its end returns after every act begun before it.

        Each act begun before the end lands or fails. The check and the record are one step, so no act that passed the
        check is missing from the record the end waits on.
        """
        self.require_hold()
        # The act ends on the hold it began on: a fork-opened view takes a hold of its own at the fork's end.
        hold = self.hold
        hold.begin_act()
        try:
            yield
        finally:
            hold.end_act()

    @asynccontextmanager
    async def fenced(self) -> AsyncIterator[SessionWrite]:
        """A write fenced by this holder's lease on the session, and on the other session of a fork it runs.

        Each write is an act through the hold (``acting``), run in the hold's writes lock.
        """
        async with self._locked_write() as locked:
            yield locked.write

    async def after_writes_in_flight(self) -> None:
        """Return once every write begun before this call has ended: the hold's writes lock taken and let go."""
        hold = await self._writes_of_the_hold()
        hold._writes.release()

    async def write_ending_the_lease(self, ends_lease: Callable[[SessionWrite], Awaitable[bool]]) -> bool:
        """Run ``ends_lease`` in one fenced write and end the hold where it answers that the lease ended; its answer."""
        async with self._locked_write() as locked:
            locked.ends_the_hold = await ends_lease(locked.write)
        return locked.ends_the_hold

    @asynccontextmanager
    async def _locked_write(self) -> AsyncIterator[_LockedWrite]:
        hold = await self._writes_of_the_hold()
        try:
            try:
                async with self.acting(), fenced_write(self.token, self.fence_ids) as write:
                    locked = _LockedWrite(write)
                    yield locked
            except Exception as failure:
                self.end_hold_on(failure)
                raise
            if locked.ends_the_hold:
                hold.end()
        finally:
            hold._writes.release()

    def end_hold_on(self, failure: BaseException) -> None:
        """End the hold on ``failure``: the drain stops before its next act; its holder's ``run`` reports.

        The first failure is the hold's: a lost lease and the worker's stop are each reported as one log line, any other
        is raised unless the hold's end reads the lease as no longer its holder's. A later, different one is logged
        beside it. A write the ended hold refused (``HoldEndedError``) is the stop's own consequence, not a failure, and
        the repeat of the failure already kept (a turn's end records it, then the turn's run records it again) is that
        failure: nothing is recorded or logged for either.
        """
        if isinstance(failure, HoldEndedError):
            return
        hold = self.hold
        if hold.failure is None:
            hold.failure = failure
        elif failure is not hold.failure:
            logger.warning(
                "session %s: the hold already ended on %r; a later failure: %r", self.session_id, hold.failure, failure
            )
        hold.end()
        hold.wake.set()

    async def take_a_hold_of_its_own(self) -> None:
        """Make a fork-opened view's hold its own, under its token.

        The hold changes in the writes lock of the hold it leaves, so no write of the view runs across the change. A
        hold that has ended is never left: the view stays on it and the change is refused (``HoldEndedError``).
        """
        hold = await self._writes_of_the_hold()
        try:
            self.require_hold()
            self.hold = Hold(self.token)
            # The waits begun on the hold left wake; a wait begun from here waits on a fresh signal.
            moved, self._hold_moved = self._hold_moved, asyncio.Event()
            moved.set()
        finally:
            hold._writes.release()

    async def _writes_of_the_hold(self) -> Hold:
        """The hold this session is held under, its writes lock acquired.

        A fork-opened view takes a hold of its own at the fork's end: a lock acquired on a hold the view has left since
        is let go and the view's own is taken.
        """
        while True:
            hold = self.hold
            await hold._writes.acquire()
            if hold is self.hold:
                return hold
            hold._writes.release()

    async def lease_is_lost(self) -> bool:
        """Whether the lease on the session is no longer this holder's, read from the store and nothing written.

        The record's ``holder`` is the one fact "who holds": a row gone or held by another is lost, and a lease lapsed
        but not taken is still this holder's, as it is to the fence.
        """
        record = await read_record(self.session_id)
        return record is None or record.holder != self.token

    async def reread(self, write: SessionWrite | None = None) -> SessionRecord:
        """Read the record again, in ``write``'s transaction where one is given."""
        if write is not None:
            self.record = await write.record(self.session_id)
            return self.record
        self.record = await read_held_record(self.session_id)
        return self.record


def turn_principal(record: SessionRecord, identity: Any) -> str:
    """The principal a turn of the session ``record`` acts as under ``identity``: its own, else the session's owner."""
    return getattr(identity, "principal", None) or record.owner


async def read_held_record(session_id: str) -> SessionRecord:
    """Read the record of a session this holder holds, outside the fence; a row gone raises ``LookupError``."""
    record = await read_record(session_id)
    if record is None:
        raise LookupError(f"session {session_id} does not exist")
    return record


__all__ = [
    "EngineCall",
    "HeldSession",
    "Hold",
    "HoldEndedError",
    "RunningTurn",
    "TurnAddress",
    "TurnBind",
    "WorkerStoppedError",
    "read_held_record",
    "turn_principal",
]
