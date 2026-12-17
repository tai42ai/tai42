"""The turns Claude Code begins by itself, each held until the session gives it a number.

Such a turn begins at the first message of a turn in flight that no numbered turn's window covers. It is
asked its number by an ``engine_turn``, one at a time, and leaves here whole by one of three ways: opened
under a number, refused, or taken into a platform turn whose ``turn`` frame crossed it. What a task run it
started writes meanwhile, beside a later turn too, is held with it, so that all of a run leaves in its order.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from claude_agent_sdk import Message, ResultMessage, TaskStartedMessage, UserMessage

from .delivery import Delivery
from .figures import Figures
from .message_table import is_echo
from .protocol import EngineEvent, EngineTurnFrame
from .turns_ledger import TurnsLedger

_UNATTRIBUTED: Final = "unattributed"


@dataclass(frozen=True, slots=True)
class ReadResult:
    """A result, and its figures, which only the order results are read in gives."""

    message: ResultMessage
    figures: Figures


#: What is read of a turn: a message as it came, a result with its figures, or the error its messages ended with.
ReadItem = Message | ReadResult | EngineEvent


@dataclass(frozen=True, slots=True)
class Held:
    """What is held, and the run it is of as it was read: the same agent may run again before it is let go."""

    item: ReadItem
    run_id: str | None


@dataclass(kw_only=True, slots=True)
class HeldTurn:
    """A turn Claude Code began, with everything read of it."""

    #: The uuid of the user row it began with, where it began with one.
    echo: str | None
    #: What began it, in Claude Code's own words; ``None`` where its first message does not tell.
    kind: str | None
    #: The unopened turns on the ledger when it began.
    standing: tuple[str, ...]
    messages: list[Held] = field(default_factory=list["Held"])
    #: The task runs whose start is among its messages.
    runs: set[str] = field(default_factory=set[str])
    #: Whether its result was read, or its messages ended with an error.
    has_ended: bool = False
    #: The ``seq`` of its ``engine_turn``, once sent.
    seq: int | None = None

    def take(self, held: Held) -> None:
        """Hold a message as the turn's last."""
        self.messages.append(held)
        if isinstance(held.item, TaskStartedMessage):
            self.runs.add(held.item.data["run_id"])


def origin_kind(origin: Mapping[str, Any] | None) -> str | None:
    """What began a turn, as its message's ``origin`` names it; ``None`` where it carries none."""
    if origin is None:
        return None
    subkind = origin.get("subkind")
    return f"{origin['kind']}/{subkind}" if subkind else origin["kind"]


class EngineTurns:
    """The held turns, in the order they began."""

    def __init__(self, delivery: Delivery, ledger: TurnsLedger) -> None:
        """Hold none."""
        self._delivery = delivery
        self._ledger = ledger
        self._held: deque[HeldTurn] = deque()
        # The turn refused before its result, which Claude Code is still ending.
        self._refused_runs = False

    @property
    def holds_any(self) -> bool:
        """Whether a turn waits for its number."""
        return bool(self._held)

    @property
    def refused_runs(self) -> bool:
        """Whether the turn in flight is one whose number was refused."""
        return self._refused_runs

    # --- What is read -----------------------------------------------------------------------

    def hold(self, held: Held) -> None:
        """Hold a message of the turn in flight, which begins here where the one before has ended."""
        if not self._held or self._held[-1].has_ended:
            self._held.append(self._begin(held.item))
        turn = self._held[-1]
        turn.take(held)
        turn.has_ended = isinstance(held.item, ReadResult)
        self.ask_next()

    def hold_beside(self, held: Held) -> None:
        """Hold a message with the turn that started its run, else behind every other one held.

        It is no part of the turn in flight.
        """
        (self._starter_of(held.run_id) or self._held[-1]).take(held)

    def holds_run(self, run_id: str | None) -> bool:
        """Whether the start of the run is held: whose the run is comes with that turn's number."""
        return self._starter_of(run_id) is not None

    def drop(self, message: ReadItem) -> None:
        """Drop a message of the refused turn, which its result ends."""
        if isinstance(message, ReadResult):
            self._refused_runs = False

    def fail(self, error: EngineEvent) -> bool:
        """End the held turn in flight by the error its messages ended with; ``False`` where none is in flight."""
        if not self._held or self._held[-1].has_ended:
            return False
        turn = self._held[-1]
        turn.take(Held(error, None))
        turn.has_ended = True
        self.ask_next()
        return True

    def release_subprocess(self) -> None:
        """Take the refused turn that still runs as ended: its Claude Code is let go, so no result of it comes."""
        self._refused_runs = False

    # --- How a held turn leaves -------------------------------------------------------------

    def ask_next(self) -> None:
        """Ask the first held turn's number, where it is not asked yet."""
        if self._held and self._held[0].seq is None:
            turn = self._held[0]
            turn.seq = self._delivery.send(lambda seq: EngineTurnFrame(seq=seq, kind=turn.kind)).seq

    def asked_by(self, seq: int) -> HeldTurn | None:
        """The turn that asked by ``seq``, still held; ``None`` where none waits for that answer."""
        return self._held[0] if self._held and self._held[0].seq == seq else None

    def open(self, seq: int, number: int) -> HeldTurn | None:
        """Let go the turn that asked by ``seq``, under its number; ``None`` where none waits for that answer."""
        turn = self.asked_by(seq)
        if turn is not None:
            self._held.popleft()
            if turn.echo is None:
                self._ledger.drop_unopened(turn.standing)
            else:
                self._ledger.open_unopened(number, turn.echo)
        return turn

    def refuse_first(self) -> None:
        """Drop the first held turn, its line on the ledger kept.

        Where its result is not read, what comes of it up to that result is to be given to ``drop``.
        """
        self._refused_runs = not self._held.popleft().has_ended

    def take_all(self, number: int) -> list[Held]:
        """Let go every held turn as part of the platform turn ``number``, their messages in order."""
        if not self._held:
            return []
        first = self._held[0]
        if first.echo is None:
            self._ledger.drop_unopened(self._ledger.read().unopened)
        else:
            self._ledger.take_unopened(number, first.echo)
        messages = [message for turn in self._held for message in turn.messages]
        self._held.clear()
        return messages

    def _starter_of(self, run_id: str | None) -> HeldTurn | None:
        return next((turn for turn in self._held if run_id in turn.runs), None)

    def _begin(self, message: ReadItem) -> HeldTurn:
        standing = self._ledger.read().unopened
        if not (isinstance(message, UserMessage) and is_echo(message)):
            return HeldTurn(echo=None, kind=None, standing=standing)
        if message.uuid is not None:
            self._ledger.record_unopened(message.uuid)
        return HeldTurn(echo=message.uuid, kind=origin_kind(message.origin) or _UNATTRIBUTED, standing=standing)
