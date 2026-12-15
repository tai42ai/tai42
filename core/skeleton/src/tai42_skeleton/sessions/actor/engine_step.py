"""The step of a command needing the engine up, from its command's execution to the write that takes it: taken once.

A turn's step runs to its ``turn.started`` write, a rewind's to its ``session.rewound`` write, its ``kind.rewind`` call
inside it. The step's command is taken by
the first of: a turn's ``turn.started`` write, an ending of the step, or the kind's report of its engine's end, whose
write ends the step with the step's ending at that end, read behind the writes in flight at every kind call of the
step, its entry and its exit.
An ending of a step taken already writes nothing, and no kind call of the step runs after it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_skeleton.sessions.writes import SessionWrite

if TYPE_CHECKING:
    from tai42_skeleton.sessions.actor.failure import Ending
    from tai42_skeleton.sessions.actor.held import HeldSession, RunningTurn


@dataclass
class EngineStep:
    """The step of one command needing the engine up: ``at_engine_end`` its ending in the report of the engine's end.

    ``taken`` once its command was taken; ``taken_at_engine_end`` where the report took it; ``turn``, where the step
    serves a turn, the turn its ``turn.started`` write opened, before the holder runs it.
    """

    at_engine_end: Ending
    taken: bool = False
    taken_at_engine_end: bool = False
    turn: RunningTurn | None = None

    def ending(self, ending: Ending) -> Ending:
        """``ending`` taking the step's command, nothing where it was taken already."""

        async def once(write: SessionWrite) -> None:
            if self.taken:
                return
            self.taken = True
            await ending(write)

        return once

    async def end(self, held: HeldSession, ending: Ending) -> None:
        """End the step with ``ending`` in one fenced write of ``held``; nothing where its command was taken already."""
        async with held.fenced() as write:
            await self.ending(ending)(write)

    async def end_at_engine_end(self, write: SessionWrite) -> None:
        """End the step in the report's ``write`` of its engine's end, unless its command was taken already."""
        if self.taken:
            return
        self.taken_at_engine_end = True
        await self.ending(self.at_engine_end)(write)

    def started(self, turn: RunningTurn) -> None:
        """Take the step's command for ``turn``, in the write of its ``turn.started``, where the step serves a turn."""
        self.taken = True
        self.turn = turn


@asynccontextmanager
async def needing_engine(held: HeldSession, at_engine_end: Ending) -> AsyncIterator[EngineStep]:
    """The step of ``held`` needing the engine up, kept on it while it runs: entered before the command's first read."""
    step = EngineStep(at_engine_end)
    held.engine_step = step
    try:
        yield step
    finally:
        held.engine_step = None


__all__ = ["EngineStep", "needing_engine"]
