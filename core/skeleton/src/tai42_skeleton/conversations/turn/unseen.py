"""``turn.unseen``: the thread's exchanges the route's target has not seen.

It is read at a turn's start, a session's reply or a tool's completion. The unseen of a thread, for
one target, is its records newer than the target's turn the read stops at, and the records that
turn's read left pending as they stand now, oldest first, never the reading turn's own batch,
projected as the participant saw them. A turn's target receives it in its ``turn`` block, and a
session is handed its lines with its turn's input, so the target's view of the thread equals the
participant's: a failed turn's line, a manual-mode exchange, an operator's line, a send made outside
a turn and another target's turns all reach the next turn the target runs.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from typing import Any, Literal, cast

from tai42_contract.interactions import MediaItem

from tai42_skeleton.conversations import cache
from tai42_skeleton.conversations.models import ConversationRecord, DeliveryStatus, MemoryRole, TargetAction, TurnTarget
from tai42_skeleton.conversations.person_thread import person_routes
from tai42_skeleton.conversations.record_query import _FILTER_RECORD_SCAN
from tai42_skeleton.conversations.thread_ids import person_id_of
from tai42_skeleton.conversations.turn.context import (
    NOTHING_CONVERTED,
    FileOutcomes,
    _event_block,
    _file_entry,
    _inbound_id_and_source,
    _participant_text,
    _record_inbound_fields,
)
from tai42_skeleton.conversations.turn.message_media import record_media
from tai42_skeleton.interactions.served_media import held_media_ids
from tai42_skeleton.interactions.served_reference import deployment_media_id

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


def _chain(record: ConversationRecord, listed: dict[str, ConversationRecord]) -> Iterator[ConversationRecord]:
    """``record``, then each record of ``listed`` it rides with, one after the other to the last."""
    riding: ConversationRecord | None = record
    while riding is not None:
        yield riding
        anchor = _anchor(riding)
        riding = listed.get(anchor) if anchor is not None else None


def _target_of(record: ConversationRecord) -> TurnTarget | None:
    """The target the record's turn belongs to, ``None`` when no turn ran for it."""
    if record.target_kind is None or record.target_name is None:
        return None
    return record.target_kind, record.target_name


def _classify(
    record: ConversationRecord, *, target: TurnTarget, skip: frozenset[str], after: tuple[float, str]
) -> _Class:
    """Where a record that rides with no other record stands for ``target``'s turn reading the unseen.

    ``"stop"`` is ``target``'s completed turn: a participant turn that started or resumed ``target``
    and ended answered or silent (a parked turn included), so it read the unseen and handed it to
    ``target``. ``"own"`` is ``target``'s output that is not a turn: a late completion that
    answered, delivered when a parked run resumed. Neither is owed. A completed turn or a late
    completion of another target is unseen.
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
        if status is None and _key(record) > after:
            # A queued message accepted after this turn's batch awaits its own turn.
            return "queued"
        if own_target and record.target_action in ("started", "resumed") and status in ("answered", "silent"):
            return "stop"
    return "unseen"


def _classify_for_session(record: ConversationRecord, *, target: TurnTarget, skip: frozenset[str]) -> _Class:
    """Where a record that rides with no other record stands for the session ``target``'s turn reading the unseen.

    ``"stop"`` is a participant message whose turn started ``target``: its kind was handed the message and the lines.
    ``"own"`` is every other record naming ``target``: the session's own words. ``"queued"`` is a participant
    message with no outcome yet. A message waiting on the session's queue is known from the queue alone
    (:func:`read_session_unseen`).
    """
    if record.message_id in skip:
        return "skip"
    own_target = _target_of(record) == target
    if record.origin != "client":
        return "own" if own_target else "unseen"
    if own_target and record.target_action == "started":
        return "stop"
    if _status(record) is None:
        return "queued"
    return "unseen"


@dataclass(frozen=True)
class MemoryLine:
    """One thread line ``target`` is owed, with the record and role it stands for and its files by their media ids."""

    record_id: str
    role: MemoryRole
    content: str
    attachments: tuple[str, ...] = ()

    def block(self) -> dict[str, object]:
        """The line as a ``turn.lines`` entry: ``{role, content, attachments}``."""
        return {"role": self.role, "content": self.content, "attachments": list(self.attachments)}


def _line_media(record: ConversationRecord, role: MemoryRole) -> tuple[str, ...]:
    """The media ids of the line's message; an attachment the platform does not serve is left out, logged."""
    media_ids: list[str] = []
    for item in record_media(record, role):
        media_id = deployment_media_id(item.url)
        if media_id is None:
            logger.warning(
                "conversations: an attachment of record %s is no medium the platform serves; it is left out of "
                "its line",
                record.message_id,
            )
            continue
        media_ids.append(media_id)
    return tuple(media_ids)


async def _held_lines(lines: tuple[MemoryLine, ...]) -> tuple[MemoryLine, ...]:
    """``lines`` without each file the platform no longer holds and each line left with no text and no file, logged."""
    held = await held_media_ids({media_id for line in lines for media_id in line.attachments})
    kept: list[MemoryLine] = []
    for line in lines:
        held_line = _held_line(line, held)
        if held_line.content or held_line.attachments:
            kept.append(held_line)
        else:
            logger.warning(
                "conversations: the %s line of record %s has no text and no file left; it is not handed",
                line.role,
                line.record_id,
            )
    return tuple(kept)


def _held_line(line: MemoryLine, held: frozenset[str]) -> MemoryLine:
    """``line`` with its files ``held`` holds; each one left out logged by its record, the id being a secret."""
    kept = tuple(media_id for media_id in line.attachments if media_id in held)
    if len(kept) == len(line.attachments):
        return line
    for media_id in line.attachments:
        if media_id not in held:
            logger.warning(
                "conversations: a file of record %s is no longer held; it is left out of its line", line.record_id
            )
    return replace(line, attachments=kept)


def _projected_lines(
    records: list[ConversationRecord], target: TurnTarget, reread: frozenset[str]
) -> tuple[MemoryLine, ...]:
    """The thread lines ``records`` project for ``target``, oldest first, their files not yet read.

    For each record, a ``user`` line for a participant's text or for a structured event as JSON text, whose turn did
    not start or resume ``target`` (a merged or superseded record takes the action and target of the last of its
    listed successors) and that is not re-read, then an ``assistant`` line for every answer the participant read that
    holds a text or a file, its content empty where it is files alone, except a taken finished outcome of ``target``,
    which is its own output. A failed turn that started or resumed ``target`` contributes its line only: the target
    received the inbound as its turn's input.
    """
    turns = {record.message_id: record for record in records}
    lines: list[MemoryLine] = []
    for record in records:
        turn = record
        if record.successor_id is not None:
            *_, turn = _chain(record, turns)
        action: TargetAction | None = turn.target_action
        own = _target_of(turn) == target
        received = own and action in ("started", "resumed")
        if record.origin == "client" and not received and record.message_id not in reread:
            said = _participant_text(record)
            if said:
                lines.append(MemoryLine(record.message_id, "user", said))
        answer = record.caller_view()["answer"]
        produced = own and action == "taken" and record.answer_status == "answered"
        read = answer or record_media(record, "assistant")
        if isinstance(answer, str) and read and not produced:
            lines.append(MemoryLine(record.message_id, "assistant", answer))
    return tuple(lines)


async def _owed_lines(
    records: list[ConversationRecord], projected: tuple[MemoryLine, ...], handed: frozenset[tuple[str, str]]
) -> tuple[MemoryLine, ...]:
    """The ``projected`` lines not ``handed`` already that hold a text or a file, each with its message's held files."""
    by_id = {record.message_id: record for record in records}
    owed = tuple(
        replace(line, attachments=_line_media(by_id[line.record_id], line.role))
        for line in projected
        if (line.record_id, line.role) not in handed
    )
    return await _held_lines(owed)


@dataclass(frozen=True)
class ThreadUnseen:
    """The unseen records of a thread for ``target``, oldest first, and what the walk learned on the way.

    ``truncated`` is set when the walk ended on its budget. ``lines`` are the lines the read lists, oldest first: the
    thread lines ``target`` neither produced nor received and was not handed already, each with its files, as
    :func:`thread_unseen` reads them once per read. ``projected`` holds, as ``(record_id, role)``, the lines the read
    lists and those it left out, as handed already or as holding neither a text nor a held file, oldest first.
    ``waiting`` holds the ids of the records older than the turn's own that the read left waiting and listed none of,
    oldest first: each participant message waiting for its own turn and every record that rides with it.
    """

    records: list[ConversationRecord]
    truncated: bool
    target: TurnTarget
    projected: tuple[tuple[str, MemoryRole], ...]
    lines: tuple[MemoryLine, ...]
    waiting: tuple[str, ...] = ()

    @property
    def pending_ids(self) -> list[str]:
        """The ids of the participant records listed still pending, oldest first."""
        return [record.message_id for record in self.records if record.origin == "client" and _status(record) is None]

    @property
    def media(self) -> list[MediaItem]:
        """The media of the records listed, each message's attachments then its answer's files, oldest first."""
        roles: tuple[MemoryRole, ...] = ("user", "assistant")
        return [item for record in self.records for role in roles for item in record_media(record, role)]

    def block(self, converted: FileOutcomes = NOTHING_CONVERTED) -> dict[str, object]:
        """The ``turn.unseen`` block: ``{truncated, entries}``, each entry as the participant saw it.

        An entry's ``outcome`` is what the caller-scoped read publishes (the text and parts the
        participant read); the record's internal ``error`` detail never enters the block. A file an
        entry holds whole carries what it was converted to, by ``converted``.
        """
        return {"truncated": self.truncated, "entries": [_entry(record, converted) for record in self.records]}

    def lines_block(self) -> list[dict[str, object]]:
        """The ``turn.lines`` block: the listed ``lines``, each ``{role, content, attachments}``."""
        return [line.block() for line in self.lines]


async def thread_unseen(
    records: list[ConversationRecord],
    *,
    truncated: bool,
    target: TurnTarget,
    memory_handed: frozenset[tuple[str, str]] = frozenset(),
    reread: frozenset[str] = frozenset(),
    waiting: tuple[str, ...] = (),
) -> ThreadUnseen:
    """The read of ``records`` for ``target``, its lines projected once, a file an owed line leaves out logged once.

    ``memory_handed`` holds the ``(record_id, role)`` lines the records the walk read stamp as handed to ``target``:
    such a line is not owed, and its files are never read. ``reread`` holds the ids of the records the stop's own read
    left pending, read again, whose ``user`` line that read handed. Each owed line's files are those the platform still
    holds.
    """
    projected = _projected_lines(records, target, reread)
    return ThreadUnseen(
        records=records,
        truncated=truncated,
        target=target,
        projected=tuple((line.record_id, line.role) for line in projected),
        lines=await _owed_lines(records, projected, memory_handed),
        waiting=waiting,
    )


def _entry(record: ConversationRecord, converted: FileOutcomes) -> dict[str, object]:
    """One ``turn.unseen`` entry: the record's id, origin, its turn's target and action, inbound and outcome."""
    published = record.caller_view()
    parts = cast("list[dict[str, Any]] | None", published["answer_parts"])
    return {
        "id": record.message_id,
        "origin": record.origin,
        "target_action": record.target_action,
        "target_kind": record.target_kind,
        "target_name": record.target_name,
        "inbound": _inbound(record, converted) if record.origin == "client" else None,
        "outcome": {
            "status": _status(record),
            "answer": published["answer"],
            "parts": None if parts is None else [_part_entry(part, converted) for part in parts],
        },
    }


def _part_entry(part: dict[str, Any], converted: FileOutcomes) -> dict[str, Any]:
    """The published answer part ``part``, its files and its header each with its outcome of ``converted``."""
    media, header = part["media"], part["header"]
    return part | {
        "media": None if media is None else [_file_entry(file, converted) for file in media],
        "header": None if header is None else _file_entry(header, converted),
    }


def _inbound(record: ConversationRecord, converted: FileOutcomes) -> dict[str, object]:
    """A participant record's inbound, in the shapes the live turn payload uses for the same facts."""
    inbound_id, source = _inbound_id_and_source(record)
    inbound: dict[str, object] = {"id": inbound_id, "kind": record.inbound_kind, "source": source}
    if record.inbound_kind == "event":
        inbound["text"] = None
        inbound["event"] = _event_block(record)
    else:
        inbound["text"] = record.inbound_text
    return inbound | _record_inbound_fields(record, converted)


class _UnseenWalk:
    """The newest-first classification of a thread's records for one target.

    The first record that is the target's own completed turn is the stop; the records it left
    pending are then visited too (:meth:`visit` with ``reread``), where a completed turn of the
    target is not owed and never a stop. A late completion of the target is its own output: not
    owed, and never the stop, so the walk goes past it to the turn that parked. A record that rides
    with another (a merged or superseded record with its successor, a send made inside a turn with
    that turn) is unseen or queued exactly when that record is, itself riding with another or not: it is
    decided at once when that record was already placed, otherwise held until it is; a stopped message
    riding the turn's own batch, which the batch does not carry, is unseen. ``classify`` places a record
    that rides with none.
    """

    def __init__(
        self, *, target: TurnTarget, skip: frozenset[str], classify: Callable[[ConversationRecord], _Class]
    ) -> None:
        self._target = target
        self._skip = skip
        self._classify = classify
        self._classified: dict[str, _Class] = {}
        self._read: dict[str, ConversationRecord] = {}
        self._held: dict[str, list[ConversationRecord]] = {}
        self.unseen: list[ConversationRecord] = []
        self.queued: list[ConversationRecord] = []

    def visit(self, record: ConversationRecord, *, reread: bool = False) -> bool:
        """Classify the next older record; ``False`` once it is the stop and the walk ends."""
        self._read[record.message_id] = record
        anchor = _anchor(record)
        if anchor is not None and record.message_id not in self._skip:
            if anchor not in self._classified:
                self._held.setdefault(anchor, []).append(record)
            else:
                self._place_rider(record, self._classified[anchor])
            return True
        verdict = self._classify(record)
        self._place(record, verdict)
        return reread or verdict != "stop"

    def _place(self, record: ConversationRecord, verdict: _Class) -> None:
        """Place ``record`` as ``verdict``, then the records held for it."""
        self._classified[record.message_id] = verdict
        if verdict == "unseen":
            self.unseen.append(record)
        elif verdict == "queued":
            self.queued.append(record)
        for rider in self._held.pop(record.message_id, []):
            self._place_rider(rider, verdict)

    def _place_rider(self, rider: ConversationRecord, verdict: _Class) -> None:
        """Place ``rider`` as the record it rides with stands, ``verdict``.

        A stopped message riding the turn's own batch is not carried by it (it is not in ``skip``): its message is
        unseen. A send made inside the turn's own record stays that turn's.
        """
        self._place(rider, "unseen" if verdict == "skip" and _status(rider) == "superseded" else verdict)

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
    """The routes whose indexes hold ``thread_id``: the turn's route, or every route the person it names spans.

    A person a link absorbed spans its survivor's routes.
    """
    person_id = person_id_of(thread_id)
    if person_id is None:
        return [route_name]
    person = await cache.get_conversations_manager().persons.get_by_id_or_survivor(person_id)
    if person is None:
        raise RuntimeError(f"conversations: thread {thread_id!r} names person {person_id!r}, which does not exist")
    return sorted(person_routes(person))


@dataclass(frozen=True)
class _WalkEnd:
    """Where a walk ended: the records it found unseen, those it re-read, whether its budget cut it."""

    unseen: list[ConversationRecord]
    reread: list[str]
    truncated: bool


async def _walk_thread(route_name: str, thread_id: str, walk: _UnseenWalk) -> _WalkEnd:
    """Walk ``thread_id`` newest first to the target's stop, then re-read what the stop's own read left pending.

    A linked person's thread is read across every route the person spans. The walk and the re-read together take at
    most the transcript search's candidate budget; a thread that reaches it ends ``truncated``, logged at WARNING. A
    failed store read raises.
    """
    route_names = await _thread_route_names(route_name, thread_id)
    store = cache.get_conversations_manager().records
    budget = _FILTER_RECORD_SCAN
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
    return _WalkEnd(unseen=unseen, reread=reread, truncated=truncated)


async def read_unseen(
    route_name: str, thread_id: str, *, target: TurnTarget, skip: frozenset[str], after: tuple[float, str]
) -> ThreadUnseen:
    """The unseen of ``thread_id`` for ``target``'s turn on ``route_name``.

    ``skip`` holds the ids of the turn's own batch (its members and the records it superseded);
    ``after`` is the batch's newest ``(created_at, message_id)``, past which a pending participant
    record is a queued message awaiting its own turn. The walk (:func:`_walk_thread`) goes newest
    first to ``target``'s newest completed turn, then reads again, as they stand now, the records
    that turn's own read left pending (its ``unseen_pending``).
    """
    walk = _UnseenWalk(
        target=target, skip=skip, classify=lambda record: _classify(record, target=target, skip=skip, after=after)
    )
    end = await _walk_thread(route_name, thread_id, walk)
    return await thread_unseen(
        sorted(end.unseen, key=_key),
        truncated=end.truncated,
        target=target,
        memory_handed=walk.memory_handed(),
        reread=frozenset(end.reread),
    )


async def read_session_unseen(
    route_name: str,
    thread_id: str,
    *,
    session_id: str,
    own: ConversationRecord,
    skip: frozenset[str],
    read_queued: Callable[[], Awaitable[frozenset[str]]],
) -> ThreadUnseen:
    """The unseen of ``thread_id`` for session ``session_id``'s turn on ``own``'s message, on ``route_name``.

    The walk (:func:`_walk_thread`) goes newest first, by the records' place in the thread, to the session's newest
    turn started from it, then reads again what that turn's read left waiting. ``skip`` holds the ids the read leaves
    out as the turn's own: at the turn's opening its batch (``own``, the messages gathered into it and the records it
    carried), so the walk goes on to the turn before; at its reply none, so the turn ``own`` started is the walk's stop
    and the reply reads what landed while the turn ran. A participant message waits
    while it has no outcome, or while its input is not yet taken on the session's queue: ``read_queued`` gives the ids
    of the records whose inputs are, read after the walk, so a message delivered while the walk ran is met there; a
    message waits with every record that rides with it. A record of the session's own words is never listed. The
    records older than ``own`` that wait are the read's ``waiting``. A line is left out as handed already where a stamp
    of the session on a record the walk read names it, and for no other reason.
    """
    target: TurnTarget = ("session", session_id)
    walk = _UnseenWalk(
        target=target, skip=skip, classify=lambda record: _classify_for_session(record, target=target, skip=skip)
    )
    end = await _walk_thread(route_name, thread_id, walk)
    queued = await read_queued()
    read = [*walk.queued, *end.unseen]
    messages_waiting = {
        record.message_id
        for record in read
        if record.origin == "client" and (_status(record) is None or record.message_id in queued)
    }
    by_id = {record.message_id: record for record in read}
    waits = [
        record for record in read if any(ridden.message_id in messages_waiting for ridden in _chain(record, by_id))
    ]
    waiting_ids = {record.message_id for record in waits}
    listed = [record for record in end.unseen if record.message_id not in waiting_ids]
    return await thread_unseen(
        sorted(listed, key=_key),
        truncated=end.truncated,
        target=target,
        memory_handed=walk.memory_handed(),
        waiting=tuple(record.message_id for record in sorted(waits, key=_key) if _key(record) < _key(own)),
    )
