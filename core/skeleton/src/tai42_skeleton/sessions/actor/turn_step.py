"""The step that serves a turn, from its command's execution to its ``turn.started``: its command taken once.

The step's command is taken by the first of: its ``turn.started`` write, an ending of the step, or the kind's report
of its engine's end, whose write ends the step with the step's ending at that end. An ending of a step taken already
writes nothing, and no kind call of the step runs after it.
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
class TurnStep:
    """The step serving one turn: ``at_engine_end`` its ending in the report of the engine's end.

    ``taken`` once its command was taken; ``taken_at_engine_end`` where the report took it; ``turn`` the turn its
    ``turn.started`` write opened, before the holder runs it.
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

    async def end_at_engine_end(self, write: SessionWrite) -> None:
        """End the step in the report's ``write`` of its engine's end, unless its command was taken already."""
        if self.taken:
            return
        self.taken_at_engine_end = True
        await self.ending(self.at_engine_end)(write)

    def started(self, turn: RunningTurn) -> None:
        """Take the step's command for ``turn``, in the write of its ``turn.started``."""
        self.taken = True
        self.turn = turn


@asynccontextmanager
async def serving_turn(held: HeldSession, at_engine_end: Ending) -> AsyncIterator[TurnStep]:
    """The step serving a turn of ``held``, kept on it while it runs: entered before the command's first read."""
    step = TurnStep(at_engine_end)
    held.turn_step = step
    try:
        yield step
    finally:
        held.turn_step = None


__all__ = ["TurnStep", "serving_turn"]
