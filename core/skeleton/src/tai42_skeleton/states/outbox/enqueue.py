"""The one small transaction before the reply: a unit's staging written durably as one pending save.

The row names the runs-index row of the outermost dispatch the unit was committed in, read off the
ambient state context. Its keys name every staged subject (its canonical and aliases) under its state, every such
subject across states, and every candidate subject of the door the run entered through; its targets
are the conversation targets of all of them. What the unit holds for its reply's outcome is
inserted in the same transaction, as one row awaiting that outcome, and so is what the turn held
before it parked, re-armed. A unit committed under a write set's key records the key in that
transaction, and writes nothing where the key is recorded. After the insert commits, the save is
applied by a root task on the serving loop, or inline when the caller runs off it. A unit saved
before its commit writes its staged records alone, in the save's own small transaction; its commit's
save is keyed on every subject those earlier saves wrote too, so its calls run only once they are applied.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.service.outcome_hold import HeldOutcomeSet

from .apply import apply_and_call, apply_row, spawn_tracked
from .keys import fold_keys, record_key, subject_keys_of, target_of_key
from .metrics import outbox_metrics
from .models import OutboxCall, OutboxItem, OutboxRow, OutboxSubject

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from typing import Any

    from psycopg import AsyncConnection

    from tai42_skeleton.states.service.base import _StatesServiceBase

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class StagedSave:
    """A unit's save before its commit: its row id, and the subject keys the unit's commit is ordered after."""

    row_id: int
    subject_keys: frozenset[str]


@dataclass(frozen=True, slots=True)
class InsertedSave:
    """What :func:`insert_pending_save` did.

    ``written`` is false when the write set's key was recorded already; ``row_id`` is the save's, ``None`` without one.
    """

    written: bool
    row_id: int | None


async def insert_pending_save(
    service: _StatesServiceBase,
    items: list[OutboxItem],
    subjects: list[OutboxSubject],
    calls: list[OutboxCall],
    *,
    held: Sequence[HeldOutcomeSet] = (),
    set_key: str | None = None,
    saved_before: Collection[str] = (),
) -> InsertedSave:
    """Write the pending save, then one row awaiting each ``held`` set's reply outcome, in one transaction.

    ``set_key`` names all of it as one write set and is recorded by the transaction's first statement: where the key is
    recorded already, nothing is written, and while another transaction records it, this one waits holding no other
    lock.

    Each awaiting row takes its id after the save's, so on a shared key the turn's own writes apply
    first, then what it held, then the next turn's. A turn's parked
    rows — what it held before it parked — are re-armed here, after the save and before the unit's
    own held sets, so the run's own writes apply first, then what it held before the park, then what
    it held after. A staged or held ``person`` subject being erased refuses the save inside
    that transaction with :class:`~tai42_skeleton.conversations.persons.PersonErasingError`, nothing
    written. A unit outside a turn with nothing held and no set key writes its save in the save's own
    small transaction. ``saved_before`` is the subject keys of the unit's saves before its commit: the save is keyed
    on them too, so its calls wait for those saves as for its own records.
    """
    ctx = current_state_context()
    turn_id = ctx.turn_id if ctx is not None else None
    if not held and set_key is None and turn_id is None:
        row_id = await _insert_save(service, items, subjects, calls, conn=None, saved_before=saved_before)
    else:
        async with service._store.begin() as conn:
            if set_key is not None and not await service._store.record_write_set(set_key, conn=conn):
                return InsertedSave(written=False, row_id=None)
            row_id = await _insert_save(service, items, subjects, calls, conn=conn, saved_before=saved_before)
            if turn_id is not None:
                await rearm_parked(service, turn_id, conn)
            for held_set in held:
                await _insert_awaiting(service, held_set, conn)
    if row_id is not None:
        outbox_metrics().enqueued.inc()
    return InsertedSave(written=True, row_id=row_id)


async def insert_staged_save(
    service: _StatesServiceBase, items: list[OutboxItem], subjects: list[OutboxSubject]
) -> StagedSave:
    """Write a unit's staged ``items`` as one pending save before the unit's commit.

    What the turn or the unit holds for the reply's outcome is written by the unit's commit, so it
    orders after this save too.
    """
    row_id = await _insert_save(service, items, subjects, [], conn=None)
    if row_id is None:
        raise AssertionError("a save of staged writes holds at least one")
    outbox_metrics().enqueued.inc()
    return StagedSave(row_id=row_id, subject_keys=frozenset(_staged_subject_keys(subjects)[1]))


async def rearm_parked(service: _StatesServiceBase, turn_id: str, conn: AsyncConnection[Any]) -> int:
    """Re-arm every row parked on ``turn_id`` on ``conn``: each re-inserted awaiting, keyed afresh; the number.

    Each row takes a new id after whatever ``conn`` wrote before, oldest first, so it orders after
    the turn's own save; its record keys are read again as a fresh hold's are.
    """
    parked = await service._store.outbox_take_parked(conn, turn_id)
    for row in parked:
        await _insert_awaiting(service, _rearmed(row, turn_id), conn)
    return len(parked)


def _rearmed(row: OutboxRow, turn_id: str) -> HeldOutcomeSet:
    return HeldOutcomeSet(
        turn_id=turn_id,
        run_id=row.run_id,
        trace_id=row.trace_id,
        parent_span_id=row.parent_span_id,
        writes=list(row.records),
        calls=list(row.calls),
        subject_keys=set(row.subject_keys),
    )


async def _insert_awaiting(service: _StatesServiceBase, held: HeldOutcomeSet, conn: AsyncConnection[Any]) -> int:
    """Insert the row awaiting ``held``'s reply outcome on ``conn``.

    Keyed as a save is: each held write's subject with its canonical and aliases, read on ``conn``,
    and the turn's candidate subjects.
    """
    record_keys: set[str] = set()
    subject_keys = set(held.subject_keys)
    written = {
        record_key(item.write.state, item.write.subject): (item.write.state, item.write.subject)
        for item in held.writes
        if item.write is not None
    }
    for state, subject in written.values():
        view = await service._store.read_record_view(state, subject, conn=conn)
        folded = (subject,) if view is None else (subject, view["canonical_subject"], *view["folded_from"])
        records, subjects = fold_keys(state, folded)
        record_keys |= records
        subject_keys |= subjects
    return await service._store.outbox_insert_awaiting(
        conn,
        turn_id=held.turn_id,
        record_keys=sorted(record_keys),
        subject_keys=sorted(subject_keys),
        targets=sorted({target_of_key(key) for key in record_keys | subject_keys}),
        states=sorted({item.write.state for item in held.writes if item.write is not None}),
        run_id=held.run_id,
        trace_id=held.trace_id,
        parent_span_id=held.parent_span_id,
        records=held.writes,
        calls=held.calls,
        admit_persons_in_txn=service._refuse_erasing_persons,
    )


async def _insert_save(
    service: _StatesServiceBase,
    items: list[OutboxItem],
    subjects: list[OutboxSubject],
    calls: list[OutboxCall],
    *,
    conn: AsyncConnection[Any] | None,
    saved_before: Collection[str] = (),
) -> int | None:
    """Insert the pending save on ``conn`` (its own transaction when ``None``); ``None`` when nothing was staged."""
    if not items and not calls:
        return None
    record_keys, subject_keys = _staged_subject_keys(subjects)
    subject_keys.update(saved_before)
    ctx = current_state_context()
    if ctx is not None:
        subject_keys.update(subject_keys_of(ctx.addressed_subjects()))
    from tai42_skeleton.monitoring import current_trace_parent

    parent = current_trace_parent()
    return await service._store.outbox_insert(
        record_keys=sorted(record_keys),
        subject_keys=sorted(subject_keys),
        targets=sorted({target_of_key(key) for key in record_keys | subject_keys}),
        states=sorted({staged.state for staged in subjects}),
        run_id=ctx.run if ctx is not None else None,
        trace_id=parent.trace_id if parent is not None else None,
        parent_span_id=parent.parent_span_id if parent is not None else None,
        records=items,
        subjects=subjects,
        calls=calls,
        turn_id=ctx.turn_id if ctx is not None else None,
        admit_persons_in_txn=service._refuse_erasing_persons,
        conn=conn,
    )


def _staged_subject_keys(subjects: Sequence[OutboxSubject]) -> tuple[set[str], set[str]]:
    """The record keys and subject keys of the staged ``subjects``, each with its canonical and aliases."""
    record_keys: set[str] = set()
    subject_keys: set[str] = set()
    for staged in subjects:
        records, staged_subjects = fold_keys(staged.state, (staged.subject, staged.canonical, *staged.aliases))
        record_keys |= records
        subject_keys |= staged_subjects
    return record_keys, subject_keys


async def dispatch_pending_save(
    service: _StatesServiceBase, row_id: int, *, has_records: bool, has_calls: bool
) -> None:
    """Start applying the save just enqueued.

    On the serving loop a root task applies its records and runs its calls. Off it (a backend
    worker's private task loop, where a task left pending may never run) the records apply inline
    and the calls are left to the next sweep pass.
    """
    from tai42_skeleton.app.instance import on_serving_loop

    if on_serving_loop():
        spawn_tracked(apply_and_call(service, row_id, has_calls=has_calls), name=f"tai-states-outbox-{row_id}")
        return
    if has_records:
        try:
            outcome = await apply_row(service, row_id)
        except Exception:
            # The save is durable: the sweep applies it, and every reader of its subjects waits for it.
            logger.exception("states outbox: pending save %s failed to apply inline; the sweep retries it", row_id)
            return
        if outcome.outcome not in ("applied", "not_pending", "failed"):
            logger.info(
                "states outbox: pending save %s was not applied inline (%s); it is left to the next sweep pass",
                row_id,
                outcome.outcome,
            )
