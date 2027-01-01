"""A run's read of the turn its input started: the turn's state, never one event of it.

The read answers the turn's end, the turn's oldest pending ask whose answer the answer door takes, or the input's drop;
a delivering route's wait reads the turn's end or the drop alone, with no bound. Each read of a turn takes the log of
the input and its turn after the last ``seq`` read, and the interactions record of each ask of the turn the log has not
ended: an ask the record no longer holds pending is passed over, and an ``external`` one by the ``answer_format`` its
event carries, its record never read: a person completes it at a link, so a caller that waits while one stands, or
meets one that came during its wait, waited for a person. Where the read finds nothing to answer it waits on the
session's log and reads again when the log may hold more; past ``TAI_SESSIONS_INPUT_WAIT_MAX_SECONDS`` it refuses, the
input left as it is, and a session removed meanwhile is refused as one the caller does not reach.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from tai42_contract.errors import ErrorKind, OperationError
from tai42_contract.interactions import AnswerFormat
from tai42_contract.tools import note_person_waited
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import RedisClient

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.interactions.asker_context import current_session_asker
from tai42_skeleton.interactions.settings import interactions_settings
from tai42_skeleton.interactions.store import InteractionStore
from tai42_skeleton.operations.errors import BadRequestError, ConflictError, NotFoundError
from tai42_skeleton.operations.interactions import pending_frame
from tai42_skeleton.operations.sessions.session_views import not_yours, reached_session
from tai42_skeleton.sessions.ask_end_events import ASK_END_EVENTS
from tai42_skeleton.sessions.event_wait import WaitBoundPassedError, WaitSessionRemovedError, wait_on_session_log
from tai42_skeleton.sessions.inputs import read_input
from tai42_skeleton.sessions.log import READ_LIMIT, LoggedEvent, read_input_events_after
from tai42_skeleton.sessions.settings import sessions_settings


class TurnWaitBoundError(OperationError):
    """The input's turn reached no state the read answers within ``TAI_SESSIONS_INPUT_WAIT_MAX_SECONDS``."""

    status: ClassVar[int] = 504
    __tai_error_kind__: ClassVar[ErrorKind] = ErrorKind.TIMED_OUT


def input_not_yours(input_id: str) -> NotFoundError:
    """The refusal of an input the caller does not read."""
    return NotFoundError(f"input {input_id} is not yours or does not exist")


@dataclass
class _TurnRead:
    """What the read has learnt of the input and its turn from the log, up to ``after``.

    ``asks`` are the asks the caller may be handed and ``link_asks`` those a person completes at a link, each while the
    log has not ended it; ``waiting`` is set once a read left the caller waiting.
    """

    session_id: str
    input_id: str
    after: int = 0
    turn: int | None = None
    dropped: str | None = None
    ended: dict[str, Any] | None = None
    final: str | None = None
    usage: dict[str, Any] | None = None
    asks: dict[str, LoggedEvent] = field(default_factory=dict[str, LoggedEvent])
    link_asks: set[str] = field(default_factory=set[str])
    waiting: bool = False

    def take(self, event: LoggedEvent) -> bool:
        """Learn ``event``; ``True`` where it starts the input's turn, so the turn's own events are read next.

        A turn's own events are those of its number with no ``work_id``: a work's event is never the turn's.
        """
        if event.seq is not None:
            self.after = event.seq
        data = event.data
        if event.event == "input.dropped" and data.get("input_id") == self.input_id:
            self.dropped = str(data["cause"])
        elif event.event == "turn.started" and data.get("input_id") == self.input_id:
            self.turn = event.turn
            return True
        elif event.turn != self.turn or self.turn is None or event.work_id is not None:
            return False
        elif event.event == "turn.ended":
            self.ended = data
        elif event.event == "message.final":
            text = data.get("text")
            self.final = text if isinstance(text, str) and text else None
        elif event.event == "usage":
            self.usage = {name: data[name] for name in ("input_tokens", "output_tokens", "cost_usd")}
        elif event.event == "ask":
            self._take_ask(str(data["ask_id"]), event)
        elif event.event in ASK_END_EVENTS:
            self.asks.pop(str(data["ask_id"]), None)
            self.link_asks.discard(str(data["ask_id"]))
        return False

    def _take_ask(self, ask_id: str, event: LoggedEvent) -> None:
        if event.data.get("answer_format") != AnswerFormat.EXTERNAL:
            self.asks[ask_id] = event
            return
        self.link_asks.add(ask_id)

    async def wait_on(self) -> None:
        """Leave the caller waiting for more of the log, through every question a person completes at a link."""
        self.waiting = True
        if self.link_asks:
            await note_person_waited()

    async def read_log(self) -> None:
        """Read the log of the input and its turn after the last ``seq`` read, to its end.

        One read where it holds fewer events than a read's bound; again from the turn's start once that is read, the
        turn's own events then read with it. A question a person completes at a link that came while the caller waits
        is one it waited through, its end in the same read or not.
        """
        while True:
            events = await read_input_events_after(
                self.session_id, self.input_id, self.turn, self.after, limit=READ_LIMIT
            )
            started = False
            for event in events:
                link_asks = len(self.link_asks)
                started = self.take(event)
                if self.waiting and len(self.link_asks) > link_asks:
                    await note_person_waited()
                if started:
                    break
            if not started and len(events) < READ_LIMIT:
                return

    def end(self) -> dict[str, Any]:
        """The ended turn's answer: ``{turn, stopped, cause?, message?, usage}``."""
        if self.ended is None or self.turn is None:
            raise AssertionError("the turn's end is answered only once the log holds it")
        answer: dict[str, Any] = {"turn": self.turn, "stopped": bool(self.ended["stopped"])}
        if "cause" in self.ended:
            answer["cause"] = self.ended["cause"]
        if self.final is not None:
            answer["message"] = self.final
        answer["usage"] = self.usage
        return answer


async def _oldest_pending_ask(asks: dict[str, LoggedEvent]) -> dict[str, Any] | None:
    """The pending frame of the oldest ask the interactions record still holds pending, or ``None``."""
    if not asks:
        return None
    settings = interactions_settings()
    store = InteractionStore(settings.key_prefix)
    async with client_ctx(RedisClient, settings.redis) as r:
        for ask_id in sorted(asks, key=lambda found: asks[found].seq or 0):
            state = await store.get_state(r, ask_id)
            if state is not None and state.status == "pending":
                return pending_frame(state.request)
    return None


async def _reached_input(session_id: str, input_id: str) -> None:
    """Refuse an input that is not of ``session_id``, or, for a restricted key, not its own."""
    try:
        record = await read_input(input_id)
    except LookupError as exc:
        raise input_not_yours(input_id) from exc
    key = restricted_identity()
    if record.session_id != session_id or (key is not None and record.key != key):
        raise input_not_yours(input_id)


async def wait_for_input_turn(session_id: str, input_id: str) -> dict[str, Any]:
    """The state of the turn ``input_id`` started: its end, ``{turn, ask}``, or the input's drop as a refusal."""
    await reached_session(session_id, delivering=True)
    asker = current_session_asker()
    if asker is not None and asker.session_id == session_id:
        raise BadRequestError("a session cannot wait on its own turn")
    await _reached_input(session_id, input_id)
    bound = sessions_settings().input_wait_max_seconds
    read = _TurnRead(session_id, input_id)

    async def answered() -> dict[str, Any] | None:
        await read.read_log()
        if read.dropped is not None:
            raise ConflictError(f"input {input_id} was dropped: {read.dropped}")
        if read.ended is not None:
            return read.end()
        ask = await _oldest_pending_ask(read.asks)
        if ask is not None:
            return {"turn": read.turn, "ask": ask}
        await read.wait_on()
        return None

    try:
        return await wait_on_session_log(session_id, answered, bound_seconds=bound)
    except WaitSessionRemovedError as exc:
        raise not_yours(session_id) from exc
    except WaitBoundPassedError as exc:
        state = "queued" if read.turn is None else "running"
        raise TurnWaitBoundError(f"the turn did not end within {bound} seconds; input {input_id} is {state}") from exc


async def until_input_ended(session_id: str, input_id: str) -> None:
    """Return once the turn ``input_id`` started has ended or the input was dropped, waited for with no bound.

    The log of the input is read from its start, so an end logged before the wait began is read as one logged after;
    a session removed meanwhile has ended every turn it held.
    """
    read = _TurnRead(session_id, input_id)

    async def ended() -> bool | None:
        await read.read_log()
        return True if read.dropped is not None or read.ended is not None else None

    try:
        await wait_on_session_log(session_id, ended)
    except WaitSessionRemovedError:
        return


__all__ = [
    "TurnWaitBoundError",
    "input_not_yours",
    "until_input_ended",
    "wait_for_input_turn",
]
