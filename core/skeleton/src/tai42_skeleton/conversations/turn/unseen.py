"""``turn.unseen``: the thread's exchanges the route's target has not seen, read at the start of a turn.

The unseen of a thread, for one target, is its records newer than this target's newest completed
turn, and the records that turn left pending as they stand now, oldest first, without the current
turn's own batch, projected as the participant saw them. A turn's target receives it in its
``turn`` block, and a session is handed its lines with its turn's input, so the target's view of the
thread equals the participant's: a failed turn's line, a manual-mode exchange, an operator's line, a
send made outside a turn and another target's turns all reach the next turn the target runs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from tai42_contract.agent_kinds import MemoryLine

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations import records as _records
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, TargetAction, TurnTarget
from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.context import _event_block, _inbound_id_and_source, _record_inbound_fields

logger = logging.getLogger("tai42_skeleton.conversations.turn")

_Class = Literal["unseen", "skip", "queued", "stop", "own"]
# The status a record's outcome stands at, for a record whose ``answer_status`` is unset: a
# channel-door silent, merged or superseded record stores its outcome on ``delivery_status`` only.
_STATUS_OF_DELIVERY: dict[DeliveryStatus, str] = {
    DeliveryStatus.SILENT: "silent",
    DeliveryStatus.SHED: "silent",
    DeliveryStatus.MERGED: "merged",
    DeliveryStatus.SUPERSEDED: "superseded",
}


def _status(record: ConversationRecord) -> str | None:
    """The record's outcome status, ``None`` while it is still pending."""
    if record.answer_status is not None:
        return record.answer_status
    return _STATUS_OF_DELIVERY.get(record.delivery_status)


def _key(record: ConversationRecord) -> tuple[float, str]:
    """The thread-index order of a record: ``(created_at, message_id)``."""
    return record.created_at, record.message_id


def _anchor(record: ConversationRecord) -> str | None:
    """The record a rider is classified with: a merged/superseded record's successor, a send's turn."""
    if record.successor_id is not None:
        return record.successor_id
    if record.origin == "send":
        return record.turn_message_id
    return None


def _target_of(record: ConversationRecord) -> TurnTarget | None:
    """The target the record's turn belongs to, ``None`` when no turn ran for it."""
    if record.target_kind is None or record.target_name is None:
        return None
    return record.target_kind, record.target_name


def _awaits_own_turn(record: ConversationRecord, *, own_target: bool) -> bool:
    """Whether ``record``'s message was taken by the target, its reply a later record's, and its turn not yet handed."""
    return own_target and record.target_action == "none" and record.reply_pending


def _classify(
    record: ConversationRecord, *, target: TurnTarget, skip: frozenset[str], after: tuple[float, str]
) -> _Class:
    """Where a record that rides with no other record stands for ``target``'s turn reading the unseen.

    ``"queued"`` is a participant message newer than the turn's batch that awaits its own turn: still
    pending, or taken by ``target`` for a turn not yet handed it. ``"stop"`` is ``target``'s completed
    turn: a participant turn that started or resumed ``target`` and ended answered or silent (a parked
    turn included), so it read the unseen and handed it to ``target``. ``"own"`` is ``target``'s output
    that is not a turn: a late completion that answered, delivered when a parked run resumed. Neither is
    owed. A completed turn or a late completion of another target is unseen.
    """
    if record.message_id in skip:
        return "skip"
    status = _status(record)
    own_target = _target_of(record) == target
    if record.origin == "operator":
        # A hand send is the operator's line; a late completion that answered is its target's own.
        if not record.operator_send and status == "answered" and own_target:
            return "own"
        return "unseen"
    if record.origin == "client":
        if _key(record) > after and (status is None or _awaits_own_turn(record, own_target=own_target)):
            return "queued"
        if own_target and record.target_action in ("started", "resumed") and status in ("answered", "silent"):
            return "stop"
    return "unseen"


@dataclass(frozen=True)
class ThreadUnseen:
    """The unseen records of a thread for ``target``, oldest first, and what the walk learned on the way.

    ``truncated`` is set when the walk ended on its budget. ``memory_handed`` holds the
    ``(record_id, role)`` lines the records the walk read stamp as handed to ``target``; ``reread``
    the ids of the records the stop's own read left pending, read again.
    """

    records: list[ConversationRecord]
    truncated: bool
    target: TurnTarget
    memory_handed: frozenset[tuple[str, str]] = frozenset()
    reread: frozenset[str] = frozenset()

    @property
    def pending_ids(self) -> list[str]:
        """The ids of the participant records listed still pending, oldest first."""
        return [record.message_id for record in self.records if record.origin == "client" and _status(record) is None]

    def memory_lines(self) -> list[MemoryLine]:
        """The thread lines ``target`` neither produced nor received, oldest first.

        For each record, a ``user`` line for a participant's text whose turn did not start or resume
        ``target`` (a merged or superseded record takes its successor's action and target), then an
        ``assistant`` line for every line the participant read, except a taken finished outcome of
        ``target``, which is its own output. A failed turn that started or resumed ``target``
        contributes its line only: the target received the inbound as its turn's input. Owed is that
        less every line in ``memory_handed``, and less the ``user`` line of a re-read record: the stop
        listed it pending, so its handing, or an earlier one, carried that line.
        """
        turns = {record.message_id: record for record in self.records}
        lines: list[MemoryLine] = []
        for record in self.records:
            turn = turns.get(record.successor_id, record) if record.successor_id is not None else record
            action: TargetAction | None = turn.target_action
            own = _target_of(turn) == self.target
            received = own and action in ("started", "resumed")
            if (
                record.origin == "client"
                and record.inbound_text
                and not received
                and record.message_id not in self.reread
            ):
                lines.append(MemoryLine(record_id=record.message_id, role="user", text=record.inbound_text))
            answer = record.caller_view()["answer"]
            produced = own and action == "taken" and record.answer_status == "answered"
            if isinstance(answer, str) and answer and not produced:
                lines.append(MemoryLine(record_id=record.message_id, role="assistant", text=answer))
        return [line for line in lines if (line.record_id, line.role) not in self.memory_handed]

    def block(self) -> dict[str, object]:
        """The ``turn.unseen`` block: ``{truncated, entries}``, each entry as the participant saw it.

        An entry's ``outcome`` is what the caller-scoped read publishes (the text and parts the
        participant read); the record's internal ``error`` detail never enters the block.
        """
        return {"truncated": self.truncated, "entries": [_entry(record) for record in self.records]}


def _entry(record: ConversationRecord) -> dict[str, object]:
    """One ``turn.unseen`` entry: the record's id, origin, its turn's target and action, inbound and outcome."""
    published = record.caller_view()
    return {
        "id": record.message_id,
        "origin": record.origin,
        "target_action": record.target_action,
        "target_kind": record.target_kind,
        "target_name": record.target_name,
        "inbound": _inbound(record) if record.origin == "client" else None,
        "outcome": {"status": _status(record), "answer": published["answer"], "parts": published["answer_parts"]},
    }


def _inbound(record: ConversationRecord) -> dict[str, object]:
    """A participant record's inbound, in the shapes the live turn payload uses for the same facts."""
    inbound_id, source = _inbound_id_and_source(record)
    inbound: dict[str, object] = {"id": inbound_id, "kind": record.inbound_kind, "source": source}
    if record.inbound_kind == "event":
        inbound["text"] = None
        inbound["event"] = _event_block(record)
    else:
        inbound["text"] = record.inbound_text
    return inbound | _record_inbound_fields(record)


class _UnseenWalk:
    """The newest-first classification of a thread's records for one target.

    The first record that is the target's own completed turn is the stop; the records it left
    pending are then visited too (:meth:`visit` with ``reread``), where a completed turn of the
    target is not owed and never a stop. A late completion of the target is its own output: not
    owed, and never the stop, so the walk goes past it to the turn that parked. A record that rides
    with another (a merged or superseded record with its successor, a send made inside a turn with
    that turn) is unseen exactly when that record is: it is decided at once when that record was
    already visited, otherwise held until it is.
    """

    def __init__(self, *, target: TurnTarget, skip: frozenset[str], after: tuple[float, str]) -> None:
        self._target = target
        self._skip = skip
        self._after = after
        self._classified: dict[str, _Class] = {}
        self._read: dict[str, ConversationRecord] = {}
        self._held: dict[str, list[ConversationRecord]] = {}
        self.unseen: list[ConversationRecord] = []

    def visit(self, record: ConversationRecord, *, reread: bool = False) -> bool:
        """Classify the next older record; ``False`` once it is the stop and the walk ends."""
        self._read[record.message_id] = record
        anchor = _anchor(record)
        if anchor is not None and record.message_id not in self._skip:
            if anchor not in self._classified:
                self._held.setdefault(anchor, []).append(record)
            elif self._classified[anchor] == "unseen":
                self.unseen.append(record)
            return True
        verdict = _classify(record, target=self._target, skip=self._skip, after=self._after)
        self._classified[record.message_id] = verdict
        riders = self._held.pop(record.message_id, [])
        if verdict == "unseen":
            self.unseen += [record, *riders]
        return reread or verdict != "stop"

    def memory_handed(self) -> frozenset[tuple[str, str]]:
        """The lines the records the walk read stamp as handed to the target."""
        return frozenset(
            (record_id, role)
            for record in self._read.values()
            if (stamp := record.memory_appended) is not None and (stamp.target_kind, stamp.target_name) == self._target
            for record_id, roles in stamp.lines.items()
            for role in roles
        )

    def unresolved_riders(self) -> list[ConversationRecord]:
        """The held riders whose record lies past the walk's end: nothing shows their turn completed."""
        return [rider for riders in self._held.values() for rider in riders]


async def _thread_route_names(route_name: str, thread_id: str) -> list[str]:
    """The routes whose indexes hold ``thread_id``: the turn's route, or every route a linked person spans."""
    person_id = person_id_of(thread_id)
    if person_id is None:
        return [route_name]
    person = await cache.get_conversations_manager().persons.get_by_id(person_id)
    if person is None:
        raise RuntimeError(f"conversations: thread {thread_id!r} names person {person_id!r}, which does not exist")
    return sorted(person_routes(person))


async def read_unseen(
    route_name: str, thread_id: str, *, target: TurnTarget, skip: frozenset[str], after: tuple[float, str]
) -> ThreadUnseen:
    """The unseen of ``thread_id`` for ``target``'s turn on ``route_name``.

    ``skip`` holds the ids of the turn's own batch (its members and the records it superseded);
    ``after`` is the batch's newest ``(created_at, message_id)``, past which a pending participant
    record is a queued message awaiting its own turn. A linked person's thread is read across every
    route the person spans. The walk (:class:`_UnseenWalk`) goes newest first to ``target``'s newest
    completed turn, then reads again, as they stand now, the records that turn's own read left
    pending (its ``unseen_pending``). The walk and the re-read together take at most the transcript
    search's candidate budget; a thread that reaches it is returned with ``truncated`` set and
    logged at WARNING. A failed store read raises.
    """
    route_names = await _thread_route_names(route_name, thread_id)
    store = cache.get_conversations_manager().records
    budget = _records._FILTER_RECORD_SCAN
    walk = _UnseenWalk(target=target, skip=skip, after=after)
    examined = 0
    stop: ConversationRecord | None = None
    truncated = False
    async for record in store.iter_thread_records(route_names, thread_id):
        if examined >= budget:
            truncated = True
            break
        examined += 1
        if not walk.visit(record):
            stop = record
            break
    reread: list[str] = []
    if stop is not None and stop.unseen_pending:
        # The list is oldest first; within the budget the newest are read, as the walk reads.
        room = budget - examined
        reread = stop.unseen_pending[-room:] if room > 0 else []
        truncated = len(reread) < len(stop.unseen_pending)
        for record in sorted(await store.load_records(reread), key=_key, reverse=True):
            walk.visit(record, reread=True)
    unseen = walk.unseen if stop is not None else [*walk.unseen, *walk.unresolved_riders()]
    if truncated:
        logger.warning(
            "conversations: the unseen of thread %r on route %r reached its budget of %d records before the "
            "target's last completed turn and what it left pending; the turn is handed the %d unseen records "
            "found within it",
            thread_id,
            route_name,
            budget,
            len(unseen),
        )
    return ThreadUnseen(
        records=sorted(unseen, key=_key),
        truncated=truncated,
        target=target,
        memory_handed=walk.memory_handed(),
        reread=frozenset(reread),
    )
