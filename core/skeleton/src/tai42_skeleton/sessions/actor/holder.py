"""The session's one holder: it holds the lease, renews it, reads the queue and executes each command in its order.

A kind's ``fail`` runs first once no turn runs; an input, a version move, a fork, a rewind, a wake, a remove and an
engine turn wait for the running turn's end and run in the order they were written; a sleep runs between turns alone; a
stop, an answer, a withdraw, an expire and a close are executed when read, a failed close left to the next hold. Before
every command but the open and the expire the deadline is read, and a passed one has the holder write and execute the
``expire`` first, the command then read again: one that expire ended is not run. The holder releases when the queue is
empty, no work is open, no bridge call runs, the engine is not up under it and no report of its end awaits the one
rule, and ends its hold when the session is removed; between its acts it ends the compute of a failure this hold wrote,
once, its disks kept, decides the engine after the kind reported its end, and brings the engine down where it is up, no
turn runs and nothing wants it, and while the engine stays up between turns it resolves and places the credentials
again before a token expires. Each pass of the drain makes one act at most. A fence that changes
no row stops it at once, dropping the exec handle and writing nothing more but one line to its own log, and so does a
failure met once the lease is no longer this holder's, the lease read once as the hold ends; the worker's stop, read
where the holder reads the queue — the drain's head, each kind call's exit, the write that would start a turn —, ends
the hold the same way; a renewal, a listener, a bridge call's task, a turn whose run or end fails, or a failure of the
drain itself otherwise ends the hold with that failure. A hold that has ended begins no act on its compute, and its
writes are acts through it (``HeldSession.acting``); its lease, renewed by no later act, lapses and the next holder
finishes from the log and the queue what this one left. A session a fork of this one is opening is held as a part of
this hold until the fork ends. An input route of this worker is told at once where the drain acts on other work: its
input is queued behind that act; a route or a kind's call waiting on this holder is answered from its task's end where
nothing answered it.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from asyncio import FIRST_COMPLETED
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from tai42_contract.agent_kinds import EngineOrigin, KindEvent, ToolBridge

from tai42_skeleton.interactions.ask.prepared import AskShape
from tai42_skeleton.sessions.actor import ask_ends, endings, engine_gone, engine_turns, forking, moves, opening, turns
from tai42_skeleton.sessions.actor.address_replies import finish_answered
from tai42_skeleton.sessions.actor.asks import AskSite, CallAsker, raise_session_ask
from tai42_skeleton.sessions.actor.bridge import end_calls_with_the_hold
from tai42_skeleton.sessions.actor.compute import drop_exec_handle, end_compute
from tai42_skeleton.sessions.actor.engine import (
    engine_down_between_turns,
    engine_wanted_between_turns,
    refresh_credentials,
)
from tai42_skeleton.sessions.actor.failure import execute_fail, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession, HoldEndedError, WorkerStoppedError
from tai42_skeleton.sessions.actor.runtime import HolderRuntime
from tai42_skeleton.sessions.actor.started_turns import answer_queued_behind, answer_started
from tai42_skeleton.sessions.actor.turn_stop import stop_due_at_engine_end, stop_turn_at_engine_end
from tai42_skeleton.sessions.ended import deadline_passed_unwritten
from tai42_skeleton.sessions.queue import Command, pending_command, pending_commands, release_hold
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.streams import (
    STREAM_START,
    commands_key,
    read_stream,
    stream_position,
)
from tai42_skeleton.sessions.writes import LeaseLostError, SessionWrite

logger = logging.getLogger(__name__)

#: The commands that wait for the running turn's end and run in their written order.
_AFTER_TURN = frozenset({"input", "agent_version", "fork", "rewind", "wake", "remove", "engine_turn", "sleep"})

#: The commands executed when read, during the turn they act on.
_AT_ONCE = frozenset({"stop", "answer", "withdraw", "expire"})


def new_holder_token() -> str:
    """A holder's token: who holds, unique per hold."""
    return secrets.token_urlsafe(18)


def _is_stop(failure: BaseException | None) -> bool:
    """Whether ``failure`` ends the hold as a stop that is no failure: the lease lost, or the worker's stop read."""
    return isinstance(failure, (LeaseLostError, WorkerStoppedError))


class Holder:
    """One worker's hold on one session."""

    def __init__(self, held: HeldSession, *, continued: bool = False) -> None:
        """Hold ``held`` with a runtime of its own and nothing answered yet.

        A ``continued`` hold takes over nothing: it continues a hold this worker made, no holder lost.
        """
        self.held = held
        self._continued = continued
        self.runtime = HolderRuntime(held, self)
        self._wake = asyncio.Event()
        self._releasing: asyncio.Future[None] | None = None
        self._failure: BaseException | None = None
        self._ended_own_lease = False
        self._task: asyncio.Task[None] | None = None
        self._own_task_started = asyncio.Event()
        self._acting = False
        self._acting_on: int | None = None
        self.engine_turn_calls: dict[int, engine_turns.EngineTurnCall] = {}

    def continue_hold(self, held: HeldSession) -> Holder:
        """The holder of a session a fork of this one opens: it continues this hold, nothing lost under it.

        Until it runs on its own it is held by this holder's task.
        """
        continued = Holder(held, continued=True)
        continued._task = self._task
        return continued

    @property
    def task(self) -> asyncio.Task[None]:
        """The task that holds the session: this holder's run, or the source's while a fork of it opens this one."""
        if self._task is None:
            raise LookupError(f"session {self.held.session_id}: its holder runs in no task")
        return self._task

    async def until_done_or_lost(self, waited: asyncio.Future[Any]) -> bool:
        """Wait until ``waited`` is done, ``True``, or the task holding the session ended first, ``False``.

        A fork-opened session's holder is held by its source's task until it runs in its own; the wait follows it.
        """
        while not waited.done():
            task = self.task
            started = None if self._own_task_started.is_set() else asyncio.ensure_future(self._own_task_started.wait())
            try:
                await asyncio.wait({waited, task} | ({started} if started else set()), return_when=FIRST_COMPLETED)
            finally:
                if started is not None:
                    started.cancel()
            if not waited.done() and task.done() and task is self.task:
                return False
        return True

    def stop(self) -> None:
        """Tell the holder its worker stops: it ends its hold between its acts, its lease left to lapse."""
        self.held.hold.stop_told = True
        self._wake.set()

    # -- the hold -------------------------------------------------------

    async def run(self) -> None:
        """Hold the session until it releases it, its lease is lost, its worker stops, or the hold's work fails.

        The hold's end settles whatever ends it, a cancel during its cleanup included: the turn cancelled. Its first
        failure is raised, or logged where a cancel takes the task before it is raised.
        """
        self._task = asyncio.current_task()
        self._own_task_started.set()
        renewal = asyncio.create_task(self._renew())
        listener = asyncio.create_task(self._listen())
        for task in (renewal, listener):
            task.add_done_callback(self.child_ended)
        try:
            try:
                if not self._continued:
                    await opening.take_over(self)
                await self._drain()
            except Exception as exc:
                self.stop_on(exc)
            finally:
                await self._end_hold(renewal, listener)
        except asyncio.CancelledError:
            self._log_failure_under_cancel()
            raise
        if self._log_stop():
            return
        if self._failure is not None:
            raise self._failure

    async def _end_hold(self, renewal: asyncio.Task[None], listener: asyncio.Task[None]) -> None:
        """End the hold: its tasks, turn and bridge calls told to end, its failure read against the lease, then awaited.

        Everything is ended before the first wait. A first cancel during the lease's read or the wait reaches the tasks
        and the turn, and is honoured once they, the bridge calls and the acts in flight through the hold
        (``HeldSession.acting``) have ended; a second cancel cuts that wait and the bridge calls with it. An act on a
        stack the holder does not own is never cancelled here. The renewal's and the listener's failures reach the hold
        through ``child_ended``; the turn's run records its own (``fail_turn``), and a failure its task ends on other
        than its cancel is the hold's.
        """
        self.held.hold.ended = True
        turn = self.held.turn
        turn_task = turn.task if turn is not None else None
        tasks: list[asyncio.Future[Any]] = [renewal, listener] if turn_task is None else [renewal, listener, turn_task]
        for task in tasks:
            task.cancel()
        calls = asyncio.gather(*end_calls_with_the_hold(self.held.bridge_calls), return_exceptions=True)
        try:
            await self._read_failure_against_the_lease()
            await asyncio.gather(
                *tasks, asyncio.shield(calls), asyncio.shield(self.held.hold.acts_done()), return_exceptions=True
            )
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, calls, asyncio.shield(self.held.hold.acts_done()), return_exceptions=True)
            raise
        finally:
            if turn_task is not None and turn_task.done() and not turn_task.cancelled():
                failure = turn_task.exception()
                if failure is not None:
                    self.stop_on(failure)

    async def _read_failure_against_the_lease(self) -> None:
        """Make the hold's failure the lost lease's stop where the lease is no longer this holder's, its cause kept.

        Read once, for a failure that is no stop where this holder did not end its lease itself. A read that fails is a
        later failure: the hold's failure stands.
        """
        failure = self._failure
        if failure is None or _is_stop(failure) or self._ended_own_lease:
            return
        try:
            lost = await self.held.lease_is_lost()
        except Exception as exc:
            self.stop_on(exc)
            return
        if lost:
            stop = LeaseLostError(self.held.session_id)
            stop.__cause__ = failure
            self._failure = stop

    def _log_stop(self) -> bool:
        """Write the one line of a stop that is no failure — the lease lost, the worker's stop read; ``True`` if one."""
        if not _is_stop(self._failure):
            return False
        if isinstance(self._failure, LeaseLostError):
            logger.warning("session %s: the lease is no longer this holder's; it stops", self.held.session_id)
        else:
            logger.info("session %s: its worker stops; the hold ends and its lease lapses", self.held.session_id)
        return True

    def _log_failure_under_cancel(self) -> None:
        """Log the hold's failure that a cancel taking the task keeps ``run`` from reporting."""
        if self._failure is None or self._log_stop():
            return
        logger.error(
            "session %s: its holder was cancelled while ending on its failure",
            self.held.session_id,
            exc_info=self._failure,
        )

    def stop_on(self, failure: BaseException) -> None:
        """End the hold on ``failure``: the exec handle dropped, the drain stops before its next act; ``run`` reports.

        The first failure is the hold's: a lost lease and the worker's stop are each reported as one log line, any other
        is raised unless the hold's end reads the lease as no longer this holder's. A later, different one is logged
        beside it. A write the ended hold refused (``HoldEndedError``) is the stop's own consequence, not a failure, and
        the repeat of the failure already kept (a turn's end records it, then the turn's run records it again) is that
        failure: nothing is recorded or logged for either.
        """
        if isinstance(failure, HoldEndedError):
            return
        if self._failure is None:
            self._failure = failure
        elif failure is not self._failure:
            logger.warning(
                "session %s: the hold already ended on %r; a later failure: %r",
                self.held.session_id,
                self._failure,
                failure,
            )
        drop_exec_handle(self.held)
        self.held.hold.ended = True
        self._wake.set()

    def child_ended(self, task: asyncio.Task[Any]) -> None:
        """The door every child task of the hold ends through: its renewal, its listener, its bridge calls.

        A child that failed stops the hold; every end wakes the drain, whose release waits for the hold's children.
        """
        failure = None if task.cancelled() else task.exception()
        if failure is not None:
            self.stop_on(failure)
        self.poke()

    async def _renew(self) -> None:
        """Renew the lease every third of it, in a fenced write that writes nothing more."""
        third = sessions_settings().lease_seconds / 3
        while True:
            await asyncio.sleep(third)
            async with self.held.fenced():
                pass

    async def run_lease_ending_write(self, ends_lease: Callable[[SessionWrite], Awaitable[bool]]) -> bool:
        """The hold's lease-ending write (``HeldSession.write_ending_the_lease``), its end noted as this holder's."""
        ended = await self.held.write_ending_the_lease(ends_lease)
        if ended:
            self._ended_own_lease = True
        return ended

    async def _listen(self) -> None:
        key = commands_key(self.held.session_id)
        position = await stream_position(key)
        while True:
            entries = await read_stream(key, position or STREAM_START, sessions_settings().stream_block_seconds)
            if entries:
                position = entries[-1][0]
                self._wake.set()

    async def holds(self) -> bool:
        """Whether this hold still serves the session, a release in progress waited out first."""
        if self._releasing is not None:
            await asyncio.shield(self._releasing)
        return not self.held.hold.ended

    def poke(self) -> None:
        """Wake the holder's drain: a turn ended, or a command was written by this worker."""
        self._wake.set()

    async def until_answered(self, command_id: int, started: asyncio.Future[int | None]) -> None:
        """Return once ``started`` is answered or this holder's task has ended: released or stopped before answering.

        A route whose input finds the drain inside another command's act, or an act of its own, is answered here:
        queued behind it. An act in flight for this very command keeps the wait: the input's execution answers it.
        """
        if self._acting and self._acting_on != command_id:
            answer_started(command_id, None)
            return
        await self.until_done_or_lost(started)

    # -- the drain ------------------------------------------------------

    async def _drain(self) -> None:
        while not self.held.hold.ended:
            self.held.read_stop()
            self._wake.clear()
            commands = await pending_commands(self.held.session_id)
            # Another task may have stopped the hold while the queue was read.
            if self.held.hold.ended:
                return
            act = self._next_act(commands)
            if act is not None:
                await self._act(*act)
                continue
            for waiting in commands:
                if waiting.kind == "input":
                    answer_started(waiting.id, None)
            if self._may_release() and await self._release():
                return
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._wait_seconds())
            except TimeoutError:
                continue

    def _next_act(self, commands: list[Command]) -> tuple[int | None, Coroutine[Any, Any, object]] | None:
        """The drain's one next act, on a command or with ``None`` on work of its own; ``None`` where none is due.

        A running turn the kind reported its engine's end during is stopped first, as a stop is, while its events have
        not ended. Once no turn runs the kind's first ``fail`` comes first: a fact about the engine the other commands
        run under. Then, before any other command, what nothing wants up is ended: the compute of a failure this hold
        wrote, once, its disks kept; else the one rule's act on an engine found gone, or its between-turn act, so no
        command runs on a compute or an engine going down.
        """
        turn = self.held.turn
        if turn is not None and stop_due_at_engine_end(turn) and self._turn_running():
            return None, stop_turn_at_engine_end(self, turn)
        answered = self._answered(commands)
        if answered is not None:
            return answered.id, finish_answered(self, answered.id)
        failing = [command for command in commands if command.kind == "fail"]
        if failing and not self._turn_running():
            return failing[0].id, self._execute(failing[0])
        if self.held.compute_to_end:
            return None, self._end_failed_compute()
        if self.held.engine_found_gone and not self._turn_running():
            turn_due = any(command.kind == "input" for command in commands)
            return None, engine_gone.decide_engine_found_gone(self, turn_due=turn_due)
        if self._engine_unwanted():
            return None, endings.shutdown_engine_between_turns(self, nothing_more)
        command = self._next(commands)
        if command is not None:
            return command.id, self._execute(command)
        if self._credentials_due():
            return None, refresh_credentials(self.held, self.runtime)
        return None

    async def _end_failed_compute(self) -> None:
        await end_compute(self.held, remove_disks=False)
        self.held.compute_to_end = False

    async def _act(self, command_id: int | None, act: Coroutine[Any, Any, object]) -> None:
        """Run one act of the drain, on ``command_id`` or, with ``None``, on work of its own.

        The routes of this worker waiting on another command of the session are answered first: queued behind it.
        """
        answer_queued_behind(self.held.session_id, command_id)
        self._acting, self._acting_on = True, command_id
        try:
            await act
        finally:
            self._acting = False

    def _credentials_due(self) -> bool:
        due = self.held.credentials_due
        return self.held.engine_up and not self._turn_running() and due is not None and due <= datetime.now(UTC)

    def _wait_seconds(self) -> float:
        block = sessions_settings().stream_block_seconds
        due = self.held.credentials_due
        if due is None or not self.held.engine_up:
            return block
        return max(0.0, min(block, (due - datetime.now(UTC)).total_seconds()))

    def _turn_running(self) -> bool:
        turn = self.held.turn
        return turn is not None and (turn.task is None or not turn.task.done())

    def _answered(self, commands: list[Command]) -> Command | None:
        """The first input or engine turn taken, not done and not the running turn's: what it owes is still to send.

        Its turn ended, or its input was dropped or ran no turn.
        """
        running = self.held.turn
        for command in commands:
            if command.kind not in {"input", "engine_turn"} or command.taken_at is None:
                continue
            if running is None or running.command_id != command.id:
                return command
        return None

    def _left_here(self, command: Command) -> bool:
        """Whether this hold took the close and its execution ended undone: it failed, and the next hold runs it."""
        return command.kind == "close" and command.taken_by == self.held.token

    def _next(self, commands: list[Command]) -> Command | None:
        commands = [command for command in commands if not self._left_here(command)]
        if not commands:
            return None
        first = commands[0]
        if first.kind == "open" or self.held.record.state == "opening":
            return first if first.kind == "open" else None
        for command in commands:
            if command.kind in _AT_ONCE:
                return command
            if command.kind == "close" and (command.payload.get("force") or not self._turn_running()):
                return command
        if self._turn_running():
            return None
        for command in commands:
            if command.kind in _AFTER_TURN or command.kind == "close":
                return command
        return None

    def _engine_unwanted(self) -> bool:
        return not self._turn_running() and self.held.engine_up and engine_down_between_turns(self.held)

    def _may_release(self) -> bool:
        return (
            not self.held.hold.stop_told
            and not self._turn_running()
            and not self.held.bridge_calls
            and not self.held.engine_found_gone
            and not (self.held.engine_up and engine_wanted_between_turns(self.held))
        )

    async def _release(self) -> bool:
        """Release the hold, its streams deleted first where the session is closed; whether it released.

        The release in flight is visible to ``holds``: a question of the hold asked meanwhile waits for its outcome.
        """
        releasing: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._releasing = releasing
        session_id, token = self.held.session_id, self.held.token
        try:
            if self.held.record.state == "closed":
                await endings.delete_held_session_streams(self.held)
            return await self.run_lease_ending_write(lambda write: release_hold(write, session_id, token))
        finally:
            self._releasing = None
            releasing.set_result(None)

    async def _written_expire(self) -> Command:
        """The ``expire`` command this holder writes on the session's queue, read back from it."""
        async with self.held.fenced() as write:
            command_id = await write.write_command(self.held.session_id, "expire", {})
        written = await pending_command(self.held.session_id, command_id)
        if written is None:
            raise LookupError(f"the expire command {command_id} is not on session {self.held.session_id}'s queue")
        return written

    async def _execute(self, command: Command) -> None:
        record = await self.held.reread()
        if command.kind not in {"open", "expire"} and deadline_passed_unwritten(record, datetime.now(UTC)):
            await endings.execute_expire(self, await self._written_expire())
            current = await pending_command(record.id, command.id)
            if current is None:
                return
            command = current
        handler = {
            "open": opening.execute_open,
            "input": turns.execute_input,
            "stop": turns.execute_stop,
            "answer": ask_ends.execute_answer,
            "withdraw": ask_ends.execute_withdraw,
            "engine_turn": engine_turns.execute_engine_turn,
            "close": endings.execute_close,
            "expire": endings.execute_expire,
            "sleep": endings.execute_sleep,
            "remove": endings.execute_remove,
            "wake": moves.execute_wake,
            "agent_version": moves.execute_agent_version,
            "rewind": moves.execute_rewind,
            "fork": forking.execute_fork,
            "fail": _execute_fail,
        }[command.kind]
        await handler(self, command)

    # -- what the runtime asks of the holder -----------------------------

    def bridge_for(self, *, work_id: str | None, turn: int | None) -> ToolBridge:
        """The bridge of the running turn, of an open work, or of an engine turn."""
        return turns.bridge_for(
            self,
            work_id=work_id,
            turn=turn,
            asker=lambda number, call_id: CallAsker(self, number, work_id, call_id),
        )

    async def emit_for_work(self, work_id: str, event: KindEvent) -> None:
        """Write one event of an open work."""
        await turns.emit_for_work(self, work_id, event)

    async def emit_for_turn(self, turn: int, event: KindEvent) -> None:
        """Write one event of an engine-originated turn."""
        await engine_turns.emit_for_engine_turn(self, turn, event)

    async def end_engine_turn(self, turn: int, origin_kind: str | None) -> None:
        """End an engine-originated turn's events, ``origin_kind`` the event's kind the engine named by its end."""
        await engine_turns.end_engine_turn(self, turn, origin_kind)

    async def open_engine_turn(self, origin: EngineOrigin, frame_id: str) -> int:
        """Open, or take up, an engine-originated turn."""
        return await engine_turns.open_engine_turn(self, origin, frame_id)

    async def fail_from_kind(self, code: str, message: str) -> None:
        """Write the kind's failure outside a turn as a ``fail`` command on the session's queue and wake the drain.

        Refused, raising and writing nothing, as the fence refuses once the hold has ended.
        """
        async with self.held.fenced() as write:
            await write.write_command(self.held.session_id, "fail", {"code": code, "message": message})
        self.poke()

    async def report_engine_gone(self, message: str) -> None:
        """Take the kind's report that its engine ended and wake the drain for the one rule after it."""
        await engine_gone.report_engine_gone(self.held, message)
        self.poke()

    async def raise_kind_ask(
        self,
        site: AskSite,
        question: str,
        answer_format: str,
        *,
        options: list[str] | None,
        schema: dict[str, Any] | None,
        expiry_at: datetime | None,
    ) -> str:
        """Raise the kind's ask at ``site`` as the session's; its id."""
        raised = await raise_session_ask(
            self,
            site,
            AskShape(question=question, options=options),
            answer_format=answer_format,
            schema=schema,
            verifier=None,
            expiry_at=expiry_at,
        )
        return raised.ask_id

    def work_turn(self, work_id: str) -> int:
        """The turn that started the open work ``work_id``."""
        return self.held.record.open_work[work_id]

    def work_is_open(self, work_id: str) -> bool:
        """Whether ``work_id`` is open on the record."""
        return work_id in self.held.record.open_work

    def turn_is_running(self, turn: int) -> bool:
        """Whether the engine-originated turn ``turn`` still runs or waits: a stopped one does until its ``end()``."""
        running = self.held.turn
        return running is not None and running.number == turn and self._turn_running()


async def _execute_fail(holder: Holder, command: Command) -> None:
    """Execute the kind's ``fail`` once no turn runs: its ``session.failed``, nothing more."""
    async with holder.held.fenced() as write:
        await execute_fail(holder.held, write, command, nothing_more)


__all__ = ["Holder", "new_holder_token"]
