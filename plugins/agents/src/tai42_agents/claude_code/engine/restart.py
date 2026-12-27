"""When a running Claude Code is restarted to get what it reads at its start alone, and when its loss ends the engine.

A restart waits for a quiet moment; a Claude Code lost with work open is the engine's end.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from .credentials import Placement
from .protocol import ReachTool


@dataclass(frozen=True, kw_only=True)
class SubprocessStart:
    """What one Claude Code subprocess is started with."""

    placement: Placement
    reach: tuple[ReachTool, ...]


@dataclass(frozen=True, kw_only=True)
class EngineActivity:
    """What the engine is doing, as of the last message read."""

    #: Whether no turn of Claude Code's runs, by its own word.
    is_idle: bool
    #: Whether background work is open.
    work_open: bool
    #: Whether a numbered turn runs, whoever began it: from the frame that numbers it to its end.
    turn_open: bool
    #: Whether a turn Claude Code began waits for its number, what was read of it untold.
    turn_held: bool


class Connect(Protocol):
    """Connects a client to a new Claude Code subprocess."""

    def __call__(self, start: SubprocessStart, *, in_turn: bool) -> Awaitable[bool]:
        """Whether a subprocess is connected; where none is, the call has said or kept why, and left none behind."""
        ...


class ClaudeCodeSubprocess:
    """The one Claude Code subprocess of an engine life: what it was started with, its restarts, and its loss.

    A restart waits for a quiet moment; a loss with work open is raised, as the engine's end, by the next call that
    may restart it or connect one for a turn.

    Its calls wait for one another, and each waits for an end under way before it goes on, so there is never a
    second subprocess beside it. A start or an end that raises or is cancelled leaves none connected; one cancelled
    as its subprocess starts or ends leaves it ending.
    """

    def __init__(
        self,
        *,
        connect: Connect,
        disconnect: Callable[[], Awaitable[None]],
        read_activity: Callable[[], EngineActivity],
        login_failed: Callable[[], bool],
    ) -> None:
        """Hold no subprocess yet.

        Args:
            connect: Connects a client, the stored conversation resumed.
            disconnect: Disconnects that client and waits for its subprocess's end.
            read_activity: What the engine is doing now.
            login_failed: Whether the login Claude Code keeps is recorded as failed.
        """
        self._connect = connect
        self._disconnect = disconnect
        self._read_activity = read_activity
        self._login_failed = login_failed
        self._placement: Placement | None = None
        self._started: SubprocessStart | None = None
        self._ending: asyncio.Future[None] | None = None
        # What the last subprocess was lost by, until another is connected.
        self._lost_by: Exception | None = None
        # Whether the last subprocess started has reached its cost limit.
        self._cost_limit_reached = False
        self._one_at_a_time = asyncio.Lock()

    @property
    def placement(self) -> Placement | None:
        """The newest placement; ``None`` before the first."""
        return self._placement

    @property
    def started(self) -> SubprocessStart | None:
        """What the connected subprocess was started with; ``None`` where none is connected."""
        return self._started

    def place(self, placement: Placement) -> None:
        """Take what the next start runs on; a subprocess that runs on other values is due a restart."""
        self._placement = placement

    def note_cost_limit(self) -> None:
        """Have the subprocess due a restart: past its cost limit it answers nothing, and a new one counts from zero."""
        self._cost_limit_reached = True

    async def restart_between_turns(self) -> None:
        """Restart the subprocess where it is due and the moment is quiet, with no turn held, on the reach it has.

        Called at each fact that can make it so: a placement, the state ``idle``, a work's end, a turn's end or
        refusal, the loss of the subprocess.
        A restart ends the client's messages, so the task that reads them cannot be the one that calls.

        Raises:
            Exception: what the last subprocess was lost by, where it left work open and no turn is held.
        """
        async with self._alone():
            activity = self._read_activity()
            if activity.turn_open or activity.turn_held:
                # The work a held turn started, or the end of one read in it, is not told yet.
                return
            self._raise_where_work_is_lost()
            if self._started is None:
                return
            if self._is_outdated(self._started) and self._is_quiet():
                await self._start(self._started.reach, in_turn=False)

    async def connect_for_turn(self, reach: Sequence[ReachTool]) -> bool:
        """Have a subprocess for a turn's query, restarted before it where that is due and the moment is quiet.

        Where the moment is not, the query runs on the subprocess as it is.

        Returns:
            Whether a subprocess is connected; where none is, the turn has no query to send.

        Raises:
            RuntimeError: nothing was placed yet.
            Exception: what the last subprocess was lost by, where it left work open.
        """
        async with self._alone():
            self._raise_where_work_is_lost()
            started = self._started
            if started is not None:
                is_due = self._is_outdated(started) or _names(started.reach) != _names(reach)
                if not (is_due and self._is_quiet()):
                    return True
            return await self._start(reach, in_turn=True)

    async def disconnect(self) -> None:
        """End the subprocess, where there is one; the next turn connects another."""
        async with self._alone():
            await self._end()

    def lose(self, error: Exception) -> None:
        """Begin the end of the subprocess, whose messages ended with ``error``; the next call waits for it.

        The end waits for the task that read the messages, so that task can call this and not ``disconnect``.
        Work left open is lost with the subprocess, and only the engine's end tells that: ``restart_between_turns``
        raises ``error`` for it once no turn is open or held, as the end of a work may be held too, and
        ``connect_for_turn`` raises it at the next turn.
        """
        self._lost_by = error
        self._begin_end()

    @asynccontextmanager
    async def held(self) -> AsyncIterator[Callable[[], Awaitable[None]]]:
        """Keep every other call waiting until the block ends; what it is given ends the subprocess, as ``disconnect``.

        Until the block calls that, the subprocess it began with is disconnected only where it is lost.
        """
        async with self._alone():
            yield self._end

    @asynccontextmanager
    async def _alone(self) -> AsyncIterator[None]:
        async with self._one_at_a_time:
            await self._wait_for_ending()
            yield

    def _raise_where_work_is_lost(self) -> None:
        if self._lost_by is not None and self._read_activity().work_open:
            raise self._lost_by

    def _is_outdated(self, started: SubprocessStart) -> bool:
        return (
            started.placement != self._placement
            or self._cost_limit_reached
            or (started.placement.runs_on_login and self._login_failed())
        )

    def _is_quiet(self) -> bool:
        activity = self._read_activity()
        return activity.is_idle and not activity.work_open

    async def _start(self, reach: Sequence[ReachTool], *, in_turn: bool) -> bool:
        if self._placement is None:
            raise RuntimeError("a turn came before any credentials frame")
        await self._end()
        # A placement taken while this connects is not what the subprocess started with.
        start = SubprocessStart(placement=self._placement, reach=tuple(reach))
        connecting = asyncio.ensure_future(self._connect(start, in_turn=in_turn))
        try:
            is_connected = await asyncio.shield(connecting)
        except asyncio.CancelledError:
            # Cancelled once: a client cancelled again as it ends its subprocess leaves that running.
            connecting.cancel()
            self._ending = asyncio.ensure_future(self._end_stopped(connecting))
            raise
        if is_connected:
            self._started = start
            self._lost_by = None
            self._cost_limit_reached = False
        return is_connected

    async def _end_stopped(self, connecting: asyncio.Future[bool]) -> None:
        await asyncio.wait({connecting})
        if not connecting.cancelled() and connecting.result():
            await self._disconnect()

    async def _end(self) -> None:
        self._begin_end()
        await self._wait_for_ending()

    def _begin_end(self) -> None:
        if self._started is not None:
            self._started = None
            self._ending = asyncio.ensure_future(self._disconnect())

    async def _wait_for_ending(self) -> None:
        if self._ending is not None:
            # Two subprocesses would write one transcript. A call cancelled here leaves the subprocess ending.
            await asyncio.shield(self._ending)
            self._ending = None


def _names(reach: Sequence[ReachTool]) -> set[str]:
    return {tool.name for tool in reach}
