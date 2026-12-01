"""The session's one holder: it holds the lease, renews it, reads the queue and executes each command in its order.

An input, a version move, a fork, a rewind, a wake, a remove and an engine turn wait for the running turn's
end and run in the order they were written; a sleep runs between turns alone; a stop, an answer, an expire and
a close are executed when read; a close that failed is left to the next hold. Before every command but the
open the deadline is read, and a passed one has the holder write and execute the ``expire`` first. The holder
releases when the queue is empty, no work is open and the engine is not up under it; while the engine stays up
between turns it resolves and places the credentials again before a token expires. A renewal that changes no
row stops it at once, writing nothing more.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime

from tai42_contract.agent_kinds import BridgeCallResult, EngineOrigin, KindEvent, ToolBridge

from tai42_skeleton.sessions.actor import endings, engine_turns, forking, moves, opening, turns
from tai42_skeleton.sessions.actor.engine import engine_wanted_between_turns, refresh_credentials
from tai42_skeleton.sessions.actor.failure import fail_session, nothing_more
from tai42_skeleton.sessions.actor.held import HeldSession
from tai42_skeleton.sessions.actor.runtime import HolderRuntime
from tai42_skeleton.sessions.actor.started_turns import answer_started
from tai42_skeleton.sessions.ended import deadline_passed_unwritten
from tai42_skeleton.sessions.queue import Command, pending_commands, release_hold
from tai42_skeleton.sessions.settings import sessions_settings
from tai42_skeleton.sessions.streams import (
    STREAM_START,
    commands_key,
    delete_session_streams,
    read_stream,
    stream_position,
)
from tai42_skeleton.sessions.writes import LeaseLostError, fenced_write

logger = logging.getLogger(__name__)

#: The commands that wait for the running turn's end and run in their written order.
_AFTER_TURN = frozenset({"input", "agent_version", "fork", "rewind", "wake", "remove", "engine_turn", "sleep"})

#: The commands executed when read, during the turn they act on.
_AT_ONCE = frozenset({"stop", "answer", "expire"})


def new_holder_token() -> str:
    """A holder's token: who holds, unique per hold."""
    return secrets.token_urlsafe(18)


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
        self._stopped = False
        self._ended = asyncio.Event()
        self.engine_turn_calls: dict[int, engine_turns.EngineTurnCall] = {}

    # -- the hold -------------------------------------------------------

    async def run(self) -> None:
        """Hold the session until it releases it or its lease is lost."""
        renewal = asyncio.create_task(self._renew())
        listener = asyncio.create_task(self._listen())
        try:
            if not self._continued:
                await opening.take_over(self)
            await self._drain()
        except LeaseLostError:
            logger.warning("session %s: the lease is no longer this holder's; it stops", self.held.session_id)
        finally:
            self._stopped = True
            renewal.cancel()
            listener.cancel()
            await asyncio.gather(renewal, listener, return_exceptions=True)
            turn = self.held.turn
            if turn is not None and turn.task is not None and not turn.task.done():
                turn.task.cancel()
            self._ended.set()
            engine_turns.refuse_waiting_calls(self)

    async def _renew(self) -> None:
        third = sessions_settings().lease_seconds / 3
        while True:
            await asyncio.sleep(third)
            try:
                async with fenced_write(self.held.token, self.held.fence_ids):
                    pass
            except LeaseLostError:
                self._stopped = True
                self._wake.set()
                return

    async def _listen(self) -> None:
        key = commands_key(self.held.session_id)
        position = await stream_position(key)
        while True:
            entries = await read_stream(key, position or STREAM_START, sessions_settings().stream_block_seconds)
            if entries:
                position = entries[-1][0]
                self._wake.set()

    @property
    def stopped(self) -> bool:
        """Whether this hold has ended: released, or stopped by a fence."""
        return self._stopped

    def poke(self) -> None:
        """Wake the holder's drain: a turn ended, or a command was written by this worker."""
        self._wake.set()

    async def until_answered(self, started: asyncio.Future[int | None]) -> None:
        """Return once ``started`` is answered or this hold has ended: it released or was stopped before answering."""
        ended = asyncio.ensure_future(self._ended.wait())
        try:
            await asyncio.wait({started, ended}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ended.cancel()

    # -- the drain ------------------------------------------------------

    async def _drain(self) -> None:
        while not self._stopped:
            self._wake.clear()
            commands = await pending_commands(self.held.session_id)
            command = self._next(commands)
            for waiting in commands:
                if waiting.kind == "input" and (command is None or waiting.id != command.id):
                    answer_started(waiting.id, None)
            if command is not None:
                await self._execute(command)
                continue
            if self._may_release() and await self._release():
                return
            if self._credentials_due():
                await refresh_credentials(self.held, self.runtime)
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._wait_seconds())
            except TimeoutError:
                continue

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

    def _may_release(self) -> bool:
        return not self._turn_running() and not (self.held.engine_up and engine_wanted_between_turns(self.held))

    async def _release(self) -> bool:
        record = await self.held.reread()
        if record.state == "closed":
            await delete_session_streams(self.held.session_id)
        return await release_hold(self.held.session_id, self.held.token)

    async def _execute(self, command: Command) -> None:
        record = await self.held.reread()
        if command.kind != "open" and deadline_passed_unwritten(record, datetime.now(UTC)):
            await endings.expire(self, None)
        handler = {
            "open": opening.execute_open,
            "input": turns.execute_input,
            "stop": turns.execute_stop,
            "answer": turns.execute_answer,
            "engine_turn": engine_turns.execute_engine_turn,
            "close": endings.execute_close,
            "expire": endings.execute_expire,
            "sleep": endings.execute_sleep,
            "remove": endings.execute_remove,
            "wake": moves.execute_wake,
            "agent_version": moves.execute_agent_version,
            "rewind": moves.execute_rewind,
            "fork": forking.execute_fork,
        }[command.kind]
        await handler(self, command)

    # -- what the runtime asks of the holder -----------------------------

    def bridge_for(self, *, work_id: str | None, turn: int | None) -> ToolBridge:
        """The bridge of the running turn, of an open work, or of an engine turn."""
        return turns.bridge_for(self, work_id=work_id, turn=turn)

    async def emit_for_work(self, work_id: str, event: KindEvent) -> None:
        """Write one event of an open work."""
        await turns.emit_for_work(self, work_id, event)

    async def emit_for_turn(self, turn: int, event: KindEvent) -> None:
        """Write one event of an engine-originated turn."""
        await engine_turns.emit_for_engine_turn(self, turn, event)

    async def end_engine_turn(self, turn: int) -> None:
        """End an engine-originated turn's events."""
        await engine_turns.end_engine_turn(self, turn)

    async def open_engine_turn(self, origin: EngineOrigin, frame_id: str) -> int:
        """Open, or take up, an engine-originated turn."""
        return await engine_turns.open_engine_turn(self, origin, frame_id)

    async def fail_from_kind(self, code: str, message: str) -> None:
        """The kind's failure outside a turn, written with the ending of the step the kind was called for."""
        ending = self.held.step_ending or nothing_more
        self.held.step_ending = None
        self.held.failed_by_kind = True
        await fail_session(self.held, code, message, ending)

    def work_is_open(self, work_id: str) -> bool:
        """Whether ``work_id`` is open on the record."""
        return work_id in self.held.record.open_work

    def turn_is_running(self, turn: int) -> bool:
        """Whether the engine-originated turn ``turn`` still runs or waits."""
        running = self.held.turn
        return running is not None and running.number == turn and not running.stopped and self._turn_running()

    async def logged_bridge_result(self, call_id: str) -> BridgeCallResult | None:
        """The result the log already holds for ``call_id``, if any."""
        return await turns.logged_bridge_result(self, call_id)


__all__ = ["Holder", "new_holder_token"]
