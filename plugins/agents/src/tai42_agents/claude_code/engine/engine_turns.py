"""The turns Claude Code begins by itself, each held until the session gives it a number.

Such a turn begins at the first message of a turn in flight that no numbered turn's window covers. It is
asked its number by an ``engine_turn``, one at a time, and leaves here whole by one of three ways: opened
under a number, refused, or taken into a platform turn whose ``turn`` frame crossed it.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from claude_agent_sdk import Message, ResultMessage, TaskStartedMessage, UserMessage

from .delivery import Delivery
from .figures import Figures
from .message_table import is_echo
from .protocol import EngineTurnFrame
from .turns_ledger import TurnsLedger

_UNATTRIBUTED: Final = "unattributed"


@dataclass(frozen=True, slots=True)
class ReadResult:
    """A result, and its figures, which only the order results are read in gives."""

    message: ResultMessage
    figures: Figures


#: A message as it is held: a result with its figures, any other as it came.
Held = Message | ReadResult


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
    #: Whether its result was read.
    has_ended: bool = False
    #: The ``seq`` of its ``engine_turn``, once sent.
    seq: int | None = None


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
        self._refused_tasks: set[str] = set()

    @property
    def holds_any(self) -> bool:
        """Whether a turn waits for its number."""
        return bool(self._held)

    @property
    def refused_runs(self) -> bool:
        """Whether the turn in flight is one whose number was refused."""
        return self._refused_runs

    # --- What is read -----------------------------------------------------------------------

    def hold(self, message: Held) -> None:
        """Hold a message of the turn in flight, which begins here where the one before has ended."""
        if not self._held or self._held[-1].has_ended:
            self._held.append(self._begin(message))
        turn = self._held[-1]
        turn.messages.append(message)
        turn.has_ended = isinstance(message, ReadResult)
        self.ask_next()

    def hold_beside(self, message: Held) -> None:
        """Hold a message behind every other one held, without its being part of the turn in flight."""
        self._held[-1].messages.append(message)

    def drop(self, message: Held) -> None:
        """Drop a message of the refused turn, or of a task it started."""
        if isinstance(message, ReadResult):
            self._refused_runs = False
        else:
            self._refused_tasks |= _tasks_started([message])

    def is_refused_task(self, task_id: str | None) -> bool:
        """Whether the task was started in a refused turn."""
        return task_id in self._refused_tasks

    def readmit_task(self, task_id: str) -> None:
        """Take the task as started anew, whatever turn started it before."""
        self._refused_tasks.discard(task_id)

    # --- How a held turn leaves -------------------------------------------------------------

    def ask_next(self) -> None:
        """Ask the first held turn's number, where it is not asked yet."""
        if self._held and self._held[0].seq is None:
            turn = self._held[0]
            turn.seq = self._delivery.send(lambda seq: EngineTurnFrame(seq=seq, kind=turn.kind)).seq

    def open(self, seq: int, number: int) -> HeldTurn | None:
        """Let go the turn that asked by ``seq``, under its number; ``None`` where none waits for that answer."""
        turn = self._answered(seq)
        if turn is not None:
            if turn.echo is None:
                self._ledger.drop_unopened(turn.standing)
            else:
                self._ledger.open_unopened(number, turn.echo)
        return turn

    def refuse(self, seq: int) -> HeldTurn | None:
        """Drop the turn that asked by ``seq``, its line on the ledger kept; ``None`` where none waits for that answer.

        Where its result is not read, what comes of it up to that result is to be given to ``drop``.
        """
        turn = self._answered(seq)
        if turn is not None:
            self._refused_tasks |= _tasks_started(turn.messages)
            self._refused_runs = not turn.has_ended
        return turn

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

    def _answered(self, seq: int) -> HeldTurn | None:
        return self._held.popleft() if self._held and self._held[0].seq == seq else None

    def _begin(self, message: Held) -> HeldTurn:
        standing = self._ledger.read().unopened
        if not (isinstance(message, UserMessage) and is_echo(message)):
            return HeldTurn(echo=None, kind=None, standing=standing)
        if message.uuid is not None:
            self._ledger.record_unopened(message.uuid)
        return HeldTurn(echo=message.uuid, kind=origin_kind(message.origin) or _UNATTRIBUTED, standing=standing)


def _tasks_started(messages: Iterable[Held]) -> set[str]:
    return {message.task_id for message in messages if isinstance(message, TaskStartedMessage)}
