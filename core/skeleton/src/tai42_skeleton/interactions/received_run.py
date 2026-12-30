"""What the run a live receiver answered comes to, taken for that receiver.

A door that answers a question and waits inline is the place the whole tree of runs above that question replies to: it
reads what the outermost of them comes to, its end or its next wait. A run that waits inline under a chain routing is a
waiter itself, and reads the end of the call it answered.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import NamedTuple

from tai42_contract.interactions import RunDoor, get_chained_resume
from tai42_kit.interactions.park_nesting import nesting_of_key

from tai42_skeleton.interactions.run_end import TakenEnd

__all__ = ["ReceivedRun", "TakenRun", "receiver_of", "receiving_run"]


class TakenRun(NamedTuple):
    """What the run that waited under ``chain_key`` came to, its state updates made, and the door it was started at."""

    end: TakenEnd
    chain_key: str
    door: RunDoor


@dataclass
class ReceivedRun:
    """What the runs the answer to ``interaction_id`` is nested in came to, taken for its receiver in the order told.

    ``read`` is the one the receiver reads, ``None`` while it read none.
    """

    interaction_id: str
    all_taken: list[TakenRun] = field(default_factory=list)
    read: TakenRun | None = None

    @property
    def taken(self) -> TakenRun | None:
        """The one for the receiver to read, the latest taken; ``None`` where no run came to anything."""
        return self.all_taken[-1] if self.all_taken else None


_received_run: ContextVar[ReceivedRun | None] = ContextVar("tai42_received_run", default=None)


@contextmanager
def receiving_run(interaction_id: str, *, receives_outcome: bool) -> Iterator[ReceivedRun]:
    """Take what the runs the answered question is nested in come to, for the span of its drive.

    Nothing is taken where nobody waits inline or where a run does, under its chain routing; nor is it then for the
    receiver of a drive around this one.
    """
    received = ReceivedRun(interaction_id)
    token = _received_run.set(received if receives_outcome and get_chained_resume() is None else None)
    try:
        yield received
    finally:
        _received_run.reset(token)


async def receiver_of(chain_key: str) -> ReceivedRun | None:
    """The receiver that reads what the run waiting under ``chain_key`` comes to, ``None`` for none.

    The stored nesting of the question it answered says so, never a run's delivery id: a question asked again in a
    receiver's turn is stored under that turn's run.
    """
    received = _received_run.get()
    if received is None or chain_key not in await nesting_of_key(received.interaction_id):
        return None
    return received
