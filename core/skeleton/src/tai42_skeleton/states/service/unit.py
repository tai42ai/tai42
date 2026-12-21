"""The unit of work over the states facet — staging, projection-served reads, pending saves.

A caller opens a unit for a scope it owns and stages write sets against it. Each staged batch is
projected with the SAME applier the persisted write path runs (the composing-shape refusal, the
guard partition, the ``_trace`` stamp, the pure op engine) into the unit's in-memory staging, and
the whole-document schema is checked once per touched subject on the document the batch leaves —
so a batch is accepted or refused as one multi-op ``apply`` would be, and a refused batch leaves
nothing of itself staged. While the unit is the ambient unit of the caller's scope, every facet
read of a staged subject is served from the projection — the committed document overlaid with the
unit's staged deltas, on a monotonic provisional sequence — so the scope reads its own staged
writes while every other scope still sees the store's committed document.

A write door (``replace``/``apply``, and ``merge`` through ``apply``) that runs while the unit is the
ambient unit STAGES into it rather than touching the store, exactly as the read seam serves staged
subjects — so a step's writes read back within the scope and roll back with a discard. A
``conn``-threaded write always goes to the store. ``defer_call`` stages a call to run after the
unit's writes apply. ``stage``'s ``on_outcome`` writes, all or nothing with the batch it projects,
and ``defer_call_on_outcome``'s calls are held until the conversation turn's reply reaches its first
announced delivery status (:mod:`tai42_skeleton.states.service.outcome_hold`).

``commit`` writes every staged write and deferred call durably as ONE pending save
(:mod:`tai42_skeleton.states.outbox`) and returns the provisional results; the save is applied
after the caller returns through :meth:`StatesService._commit_writes`; what is held for the
outcome is written in the same transaction, as a row awaiting it. A commit under a ``set_key``
records the key in that transaction, and writes nothing where the key is recorded. Per subject, the already
validated projected document is written under a compare-and-set on the base ``seq`` and the
declaration ``version`` it was staged under; a moved base, a moved version or a ledger conflict
replays that subject's writes through the store's apply path instead, validated once per staged
batch. ``save_staged`` writes what is staged so far as a pending save of its own and leaves the unit
open: its staging starts again from the store, whose next read of a saved subject waits for the save,
and ``commit`` writes the rest. The deferred calls and what is held for the outcome stay on the unit
until its commit. ``discard`` drops the staging. A unit neither committed nor discarded when its
scope ends is discarded at teardown and the discard is logged.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from tai42_contract.states.errors import InvalidPathError
from tai42_contract.states.models import ApplyResult, StateSubject, UnitCommitResult
from tai42_contract.states.ops import validate_op
from tai42_contract.states.unit import StateUnitClosedError, StateUnitSaveFailedError
from tai42_kit.states.apply import apply_ops as apply_path_ops
from tai42_kit.states.apply import guard_skip_rows, partition_guarded
from tai42_kit.states.record_validation import validate_document

from tai42_skeleton.runs.recorded_values import named_error_text
from tai42_skeleton.states.outbox.calls import deferred_call_kind
from tai42_skeleton.states.outbox.drain import drained
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.models import OutboxCall, OutboxItem, OutboxPending, OutboxSubject
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.outcome_hold import OutcomeHold
from tai42_skeleton.states.service.staging import StagedItemRecord, StagedReplace, outbox_item
from tai42_skeleton.states.store.trace import _refuse_composing_shape, stamp_trace, trace_stamp
from tai42_skeleton.states.store.writes import ProjectedWrite

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from psycopg import AsyncConnection
    from tai42_contract.states.models import StateBatchWrite, WriteOrigin

    from tai42_skeleton.states.store.base import ApplyEntry

logger = logging.getLogger(__name__)

# The smallest gap the provisional sequence advances by, so two staged writes are strictly
# ordered even inside one wall-clock tick — enough for a reader ordering staged writes.
_SEQ_EPSILON = 1e-6

_SubjectKey = tuple[str, str, str, str, str]
_ApplyContext = tuple[int, list[str], "ApplyEntry"]


# The ambient unit of work bound to the caller's scope. Homed here (not the kit) because only the
# skeleton's own facet reads consult it; a door outside any unit reads ``None`` and writes straight to the store.
_current_state_unit: ContextVar[_StateUnit | None] = ContextVar("tai42_states_unit", default=None)


def current_state_unit() -> _StateUnit | None:
    """The unit of work bound to the caller's scope, or ``None`` outside one."""
    return _current_state_unit.get()


def _subject_where(state: str, subject: StateSubject) -> str:
    return f"state {state!r} subject {subject.target_kind}/{subject.target_name}/{subject.kind}/{subject.key}"


class _StateUnit:
    """The staging + projection state of one open unit of work.

    Holds the ordered staged writes with their stage records, the per-subject projected document
    and its provisional sequence, the base committed views read once per touched subject, the
    per-state apply context (declaration version, subject kinds, entry), the ``op_id`` set that
    makes a staged replay answer ``applied=False``, the deferred calls and the writes held for the
    reply's outcome. One unit belongs to one scope on one event loop. The scope's tasks may stage,
    save and commit at once: each such act ends before the next starts, so a refused batch rolls
    back itself alone and a save writes whole batches.
    """

    def __init__(self, service: _StatesServiceBase) -> None:
        self._service = service
        self._staged: list[StateBatchWrite | StagedReplace] = []
        self._records: list[StagedItemRecord] = []
        self._staged_op_ids: set[str] = set()
        self._base: dict[_SubjectKey, dict[str, Any] | None] = {}
        self._contexts: dict[str, _ApplyContext] = {}
        self._projected: dict[_SubjectKey, dict[str, Any]] = {}
        self._proj_seq: dict[_SubjectKey, float] = {}
        self._last_seq = 0.0
        self._batches = 0
        self._calls: list[OutboxCall] = []
        self._outcome = OutcomeHold(service)
        self._closed = False
        self._save_failure: BaseException | None = None
        self._saved_subject_keys: set[str] = set()
        self._staging = asyncio.Lock()

    # -- lifecycle guards ----------------------------------------------------
    def _ensure_no_failed_save(self) -> None:
        if self._save_failure is not None:
            raise StateUnitSaveFailedError(
                "a save of this unit of work failed and ended it, its staging dropped: "
                f"{named_error_text(self._save_failure)}"
            ) from self._save_failure

    def _ensure_open(self) -> None:
        self._ensure_no_failed_save()
        if self._closed:
            raise StateUnitClosedError("this unit of work is already committed or discarded")

    @staticmethod
    def _key(state: str, subject: StateSubject) -> _SubjectKey:
        return (state, subject.target_kind, subject.target_name, subject.kind, subject.key)

    # -- projection-served read (consulted by the facet's readers) -----------
    def projected_view(self, state: str, subject: StateSubject) -> dict[str, Any] | None:
        """The projected read view for ``subject``, or ``None`` when the unit has staged nothing for it.

        ``None`` sends the reader to the store's committed document; a value is the committed
        document overlaid with this unit's staged deltas, on the provisional sequence.
        """
        key = self._key(state, subject)
        if key not in self._projected:
            return None
        base = self._base.get(key)
        return {
            "data": self._projected[key],
            "seq": self._proj_seq[key],
            "canonical_subject": base["canonical_subject"] if base is not None else subject,
            "folded_from": base["folded_from"] if base is not None else [],
        }

    # -- staging -------------------------------------------------------------
    async def stage(
        self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> list[ApplyResult]:
        """Project ``writes`` as one batch and hold ``on_outcome`` for the turn's reply; all or nothing.

        Each touched subject's document is validated once. The hold runs last and changes nothing
        until every held write is validated, so a refused hold leaves only the projection to roll back.
        """
        async with self._staging:
            self._ensure_open()
            snapshot = self._snapshot()
            batch = self._next_batch()
            try:
                out: list[ApplyResult] = []
                touched: dict[_SubjectKey, tuple[str, StateSubject]] = {}
                for item in writes:
                    record = await self._stage_one(item, batch)
                    self._staged.append(item)
                    self._records.append(record)
                    out.append(record.provisional)
                    if record.applied_ops:
                        touched[self._key(item.state, item.subject)] = (item.state, item.subject)
                for key, (state, subject) in touched.items():
                    _version, _kinds, entry = await self._apply_context(state)
                    validate_document(entry.validator, self._projected[key], where=_subject_where(state, subject))
                if on_outcome:
                    await self._outcome.hold(list(on_outcome), self._apply_context)
            except BaseException:
                self._restore(snapshot)
                raise
            return out

    async def stage_replace(
        self, state: str, subject: StateSubject, data: dict[str, Any], origin: WriteOrigin
    ) -> ApplyResult:
        """Stage a whole-document replace, projecting ``data`` as the subject's document for later reads."""
        async with self._staging:
            self._ensure_open()
            snapshot = self._snapshot()
            batch = self._next_batch()
            item = StagedReplace(state=state, subject=subject, data=data, origin=origin)
            try:
                record = await self._project_replace(item, batch)
            except BaseException:
                self._restore(snapshot)
                raise
            self._staged.append(item)
            self._records.append(record)
            return record.provisional

    def _next_batch(self) -> int:
        batch = self._batches
        self._batches += 1
        return batch

    async def _apply_context(self, state: str) -> _ApplyContext:
        ctx = self._contexts.get(state)
        if ctx is None:
            ctx = await self._service._store.read_apply_context(state, catalog=self._service._catalog)
            self._contexts[state] = ctx
        return ctx

    async def _base_view(self, state: str, subject: StateSubject) -> dict[str, Any] | None:
        key = self._key(state, subject)
        if key not in self._base:
            # Direct store read — the unit's own base is the store's committed document, never its
            # own projection (which is what the reader chokepoint would serve). An outstanding
            # pending save on the subject is applied first, so the base is the latest committed one.
            self._base[key] = await drained(
                self._service, lambda: self._service._store.read_record_view(state, subject)
            )
        return self._base[key]

    async def _stage_one(self, item: StateBatchWrite, batch: int) -> StagedItemRecord:
        _version, subject_kinds, _entry = await self._apply_context(item.state)
        await self._service._validate_subject_admitted(subject_kinds, item.state, item.subject)
        # The base the commit compares against is read before a program reads the record, so a write landing between
        # the two moves the base and the commit runs the program again over it.
        await self._base_view(item.state, item.subject)
        if item.ops is not None:
            if not isinstance(item.ops, list):
                raise InvalidPathError("ops must be a list of operations")
            ops = item.ops
        else:
            if item.template_jq is None:
                raise AssertionError
            ops = await self._service._resolve_template_jq_ops(item.state, item.subject, item.template_jq, item.input)
        for i, op in enumerate(ops):
            validate_op(op, where=f"ops[{i}]")
        return await self._project(item, ops, batch)

    async def _project(self, item: StateBatchWrite, ops: list[dict[str, Any]], batch: int) -> StagedItemRecord:
        """Project one staged write onto the subject's document (no schema check: the batch checks it once)."""
        version, _kinds, entry = await self._apply_context(item.state)
        key = self._key(item.state, item.subject)
        base = await self._base_view(item.state, item.subject)
        base_seq = base["seq"] if base is not None else None
        completed = self._service._complete_origin(item.origin)

        def record(result: ApplyResult, *, applied_ops: list[dict[str, Any]], ledger: bool) -> StagedItemRecord:
            return StagedItemRecord(
                applied_ops=applied_ops,
                paths=[list(op.get("path") or []) for op in applied_ops],
                op_id=item.op_id,
                batch=batch,
                completed_origin=completed,
                ledger=ledger,
                row=bool(applied_ops),
                version=version,
                base_seq=base_seq,
                document=self._projected.get(key),
                provisional=result,
            )

        unapplied = ApplyResult(applied=False, data=None, seq=None, skipped=[])
        if not ops:
            return record(unapplied, applied_ops=[], ledger=False)
        op_id = item.op_id
        if op_id is not None and (op_id in self._staged_op_ids or await self._service._store.op_applied(op_id)):
            # A staged replay: no re-write, no projection change — the ledger answers the same at commit.
            return record(unapplied, applied_ops=[], ledger=False)
        current = self._projected.get(key)
        if current is None:
            current = base["data"] if base is not None else {}
        # The composing-shape refusal, guard partition, trace stamp and pure op engine — the same
        # applier the persisted write path runs, so the projection matches the commit.
        _refuse_composing_shape(ops, entry.regime_paths)
        applied_ops, guard_skipped = partition_guarded(current, ops)
        skipped = guard_skip_rows(guard_skipped)
        if op_id is not None:
            self._staged_op_ids.add(op_id)
        ledger = op_id is not None
        if not applied_ops:
            if base is not None or key in self._projected:
                seq = self._proj_seq.get(key, base_seq if base_seq is not None else 0.0)
                return record(
                    ApplyResult(applied=True, data=current, seq=seq, skipped=skipped), applied_ops=[], ledger=ledger
                )
            return record(
                ApplyResult(applied=True, data=None, seq=None, skipped=skipped), applied_ops=[], ledger=ledger
            )
        if entry.traced_paths:
            stamp_trace(applied_ops, entry.traced_paths, trace_stamp(completed))
        merged = apply_path_ops(current, applied_ops)
        seq = self._next_seq(base_seq if base_seq is not None else 0.0)
        self._projected[key] = merged
        self._proj_seq[key] = seq
        return record(
            ApplyResult(applied=True, data=merged, seq=seq, skipped=skipped), applied_ops=applied_ops, ledger=ledger
        )

    async def _project_replace(self, item: StagedReplace, batch: int) -> StagedItemRecord:
        """Project a staged replace onto the subject's document on a fresh provisional sequence.

        Validates ``data`` whole against the effective schema and mirrors the persisted replace door (no
        composing-shape refusal and no ``_trace`` stamp), so the projection matches what the commit writes.
        """
        version, subject_kinds, entry = await self._apply_context(item.state)
        await self._service._validate_subject_admitted(subject_kinds, item.state, item.subject)
        validate_document(entry.validator, item.data, where=_subject_where(item.state, item.subject))
        key = self._key(item.state, item.subject)
        base = await self._base_view(item.state, item.subject)
        base_seq = base["seq"] if base is not None else None
        new_doc = deepcopy(item.data)
        seq = self._next_seq(base_seq if base_seq is not None else 0.0)
        self._projected[key] = new_doc
        self._proj_seq[key] = seq
        return StagedItemRecord(
            applied_ops=[],
            paths=[[]],
            op_id=None,
            batch=batch,
            completed_origin=self._service._complete_origin(item.origin),
            ledger=False,
            row=True,
            version=version,
            base_seq=base_seq,
            document=new_doc,
            provisional=ApplyResult(applied=True, data=new_doc, seq=seq, skipped=[]),
        )

    def _next_seq(self, base_seq: float) -> float:
        candidate = max(time.time(), self._last_seq + _SEQ_EPSILON, base_seq + _SEQ_EPSILON)
        self._last_seq = candidate
        return candidate

    # -- deferred calls -------------------------------------------------------
    async def defer_call(self, tool: str, arguments: dict[str, Any]) -> None:
        """Stage a call of ``tool`` with ``arguments`` to run after the unit's pending save applies.

        The registered ``tool`` call kind captures it with the caller's identity, state context,
        run attribution and trace; it is dropped with the unit on discard.
        """
        self._ensure_open()
        payload = await deferred_call_kind("tool").capture(tool, arguments)
        self._calls.append(OutboxCall(kind="tool", target=tool, payload=payload))

    # -- calls held for the reply's outcome ----------------------------------
    async def defer_call_on_outcome(self, tool: str, arguments: dict[str, Any]) -> None:
        """Capture a call of ``tool`` with ``arguments`` to run when this turn's reply reaches its first status.

        That status is handed in the arguments under ``status``. Captured as :meth:`defer_call`
        captures; dropped with the unit on discard; written at commit, in the pending save's transaction.
        """
        self._ensure_open()
        await self._outcome.hold_call(tool, arguments)

    # -- commit / discard ----------------------------------------------------
    def pending_save(self) -> tuple[list[OutboxItem], list[OutboxSubject], list[OutboxCall], list[ApplyResult]]:
        """The unit's staging as one pending save: its items, subjects and calls, and the provisional results."""
        items = [outbox_item(write, record) for write, record in zip(self._staged, self._records, strict=True)]
        subjects: dict[_SubjectKey, OutboxSubject] = {}
        for write, record in zip(self._staged, self._records, strict=True):
            key = self._key(write.state, write.subject)
            base = self._base.get(key)
            subjects[key] = OutboxSubject(
                state=write.state,
                subject=write.subject,
                canonical=base["canonical_subject"] if base is not None else write.subject,
                aliases=list(base["folded_from"]) if base is not None else [],
                base_seq=record.base_seq,
                declaration_version=record.version,
                projected=record.document,
            )
        return items, list(subjects.values()), list(self._calls), [r.provisional for r in self._records]

    async def commit(self, *, set_key: str | None = None) -> UnitCommitResult:
        """Write the staging not saved yet as one pending save, and what is held for the outcome, in one transaction.

        ``set_key`` names the whole as one write set: recorded with it, and where it is recorded already nothing is
        written and every staged write answers unapplied.
        """
        # The outbox imports the unit's staging shapes; the unit reaches it at commit.
        from tai42_skeleton.states.outbox.enqueue import dispatch_pending_save, insert_pending_save

        async with self._staging:
            self._ensure_open()
            items, subjects, calls, provisional = self.pending_save()
            held = self._outcome.sets
            outcome_writes = self._outcome.write_count()
            outcome_calls = self._outcome.call_count()
            inserted = await insert_pending_save(
                self._service,
                items,
                subjects,
                calls,
                held=held,
                set_key=set_key,
                saved_before=self._saved_subject_keys,
            )
            self._closed = True
            self._clear()
        if not inserted.written:
            logger.info("states unit of work: write set %s is already written; nothing of this commit is", set_key)
            return UnitCommitResult(
                results=[ApplyResult(applied=False, data=None, seq=None, skipped=[]) for _ in provisional]
            )
        row_id = inserted.row_id
        if row_id is None:
            return UnitCommitResult(results=provisional, outcome_writes=outcome_writes, outcome_calls=outcome_calls)
        await dispatch_pending_save(self._service, row_id, has_records=bool(items), has_calls=bool(calls))
        return UnitCommitResult(
            results=provisional,
            outbox_id=str(row_id),
            deferred_calls=len(calls),
            outcome_writes=outcome_writes,
            outcome_calls=outcome_calls,
        )

    async def save_staged(self) -> UnitCommitResult:
        """Write what is staged so far as one pending save and go on from the store; an empty result where none is.

        The deferred calls and what is held for the reply's outcome stay for the commit, whose save is
        ordered after this one on its subjects, so the calls run only once this save is applied. A save that
        fails, a cancelled one included, may have landed, so it is never tried again: the unit ends
        with it, and every later act on the unit raises :class:`StateUnitSaveFailedError` from its error.
        """
        # The outbox imports the unit's staging shapes; the unit reaches it at a save.
        from tai42_skeleton.states.outbox.enqueue import dispatch_pending_save, insert_staged_save

        async with self._staging:
            self._ensure_no_failed_save()
            if self._closed or not self._staged:
                return UnitCommitResult()
            items, subjects, _calls, provisional = self.pending_save()
            try:
                saved = await insert_staged_save(self._service, items, subjects)
            except BaseException as exc:
                self._save_failure = exc
                self._closed = True
                self._clear()
                raise
            self._saved_subject_keys |= saved.subject_keys
            self._clear_staging()
        await dispatch_pending_save(self._service, saved.row_id, has_records=True, has_calls=False)
        return UnitCommitResult(results=provisional, outbox_id=str(saved.row_id))

    async def discard(self) -> None:
        self._ensure_open()
        self._closed = True
        self._clear()

    async def _teardown_discard(self, *, exception: bool) -> None:
        if self._closed:
            return
        self._closed = True
        logger.warning(
            "states unit of work discarded at scope teardown with no explicit commit or discard (%s); "
            "%d staged write(s) dropped",
            "an exception was in flight" if exception else "clean exit",
            len(self._staged),
        )
        if self._calls:
            logger.warning("states unit of work: %d deferred call(s) dropped with it", len(self._calls))
        if self._outcome.write_count() or self._outcome.call_count():
            logger.warning(
                "states unit of work: %d write(s) and %d call(s) held for the reply's outcome dropped with it",
                self._outcome.write_count(),
                self._outcome.call_count(),
            )
        self._clear()

    def _clear(self) -> None:
        self._calls.clear()
        self._outcome.clear()
        self._clear_staging()

    def _clear_staging(self) -> None:
        """Drop the staged writes with everything read and projected for them."""
        self._staged.clear()
        self._records.clear()
        self._staged_op_ids.clear()
        self._projected.clear()
        self._proj_seq.clear()
        self._base.clear()
        self._contexts.clear()

    # -- refused-batch rollback ----------------------------------------------
    def _snapshot(self) -> dict[str, Any]:
        """The staging a refused batch rolls back to."""
        return {
            "staged": len(self._staged),
            "records": len(self._records),
            "projected": dict(self._projected),
            "proj_seq": dict(self._proj_seq),
            "op_ids": set(self._staged_op_ids),
            "last_seq": self._last_seq,
            "base": dict(self._base),
            "contexts": dict(self._contexts),
        }

    def _restore(self, snapshot: dict[str, Any]) -> None:
        del self._staged[snapshot["staged"] :]
        del self._records[snapshot["records"] :]
        self._projected = snapshot["projected"]
        self._proj_seq = snapshot["proj_seq"]
        self._staged_op_ids = snapshot["op_ids"]
        self._last_seq = snapshot["last_seq"]
        self._base = snapshot["base"]
        self._contexts = snapshot["contexts"]


@asynccontextmanager
async def _open_unit(service: _StatesServiceBase) -> AsyncIterator[_StateUnit]:
    """Bind a fresh unit as the ambient unit for the block, discarding it at teardown if unresolved."""
    unit = _StateUnit(service)
    token = _current_state_unit.set(unit)
    try:
        try:
            yield unit
        except BaseException:
            await unit._teardown_discard(exception=True)
            raise
        else:
            await unit._teardown_discard(exception=False)
    finally:
        _current_state_unit.reset(token)


def replace_result(result: ApplyResult, seq: float | None) -> ApplyResult:
    """``result`` with the committed ``seq``."""
    return result.model_copy(update={"seq": seq})


class _UnitMixin(_StatesServiceBase):
    """The facet's unit-of-work seam: open a unit, and serve every record read from a bound unit."""

    def open_unit(self) -> AbstractAsyncContextManager[_StateUnit]:
        self._ensure_available()
        return _open_unit(self)

    async def save_staged(self) -> UnitCommitResult:
        """Save what the ambient unit has staged so far, the unit left open; an empty result where there is nothing."""
        unit = current_state_unit()
        return UnitCommitResult() if unit is None else await unit.save_staged()

    async def write_set_recorded(self, set_key: str) -> bool:
        """Whether the write set ``set_key`` names is recorded in the ledger, as written or as closed."""
        self._ensure_available()
        return await self._store.op_applied(set_key)

    async def record_write_set(self, set_key: str) -> None:
        """Close the write set ``set_key`` names: record it in the ledger in a transaction of its own, writing nothing.

        A commit under ``set_key`` that is under way ends first; where it wrote the set, the set stays written.
        """
        self._ensure_available()
        async with self._store.begin() as conn:
            await self._store.record_write_set(set_key, conn=conn)

    async def enqueue_batch(
        self, items: Sequence[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> UnitCommitResult:
        """Stage ``items`` into a fresh unit and enqueue it as one pending save.

        ``on_outcome`` is held for the turn's reply. Nothing is enqueued for no items.

        The unit is BOUND as the ambient unit while it stages, so an item's update program reads
        the projection the earlier items of the batch leave, exactly as a bound caller's unit does.
        """
        if not items and not on_outcome:
            return UnitCommitResult(results=[])
        async with self.open_unit() as unit:
            await unit.stage(list(items), on_outcome=on_outcome)
            return await unit.commit()

    async def _commit_writes(
        self,
        writes: Sequence[StateBatchWrite | StagedReplace],
        *,
        staged: Sequence[StagedItemRecord] | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> list[ApplyResult]:
        """Apply an ordered write set — ops/template_jq batch items and whole-document replaces — as ONE transaction.

        One :class:`ApplyResult` per item in input order. Items are STABLY sorted by ``(state, subject)``
        so two concurrent multi-subject commits take the per-declaration locks in one order rather than
        opposing; items sharing a ``(state, subject)`` keep their input order, so a subject's writes land
        as authored. Any item that raises propagates out of the transaction, rolling the WHOLE batch back
        — no partial write survives, loud. An empty set returns ``[]`` without opening a transaction.

        Without ``staged`` (``apply_batch``) each item is dispatched on the shared connection — a replace
        through :meth:`replace`, an ``ops`` item through :meth:`apply`, a ``template_jq`` item through
        :meth:`apply_template_jq` — so items on one subject read each other's uncommitted writes in
        order. With ``staged`` (a unit's commit, one record per item) each subject's validated projected
        document is written under a compare-and-set; a subject whose base, declaration version or
        ledger moved replays its items through the store's apply path, validated once per staged batch.
        With ``conn`` everything runs on the caller's transaction (no ``begin``, no commit of its own).
        """
        if not writes:
            return []
        order = sorted(range(len(writes)), key=lambda i: self._subject_sort_key(writes[i]))
        if conn is not None:
            return await self._commit_on(conn, writes, order, staged)

        async def own_transaction() -> list[ApplyResult]:
            async with self._store.begin() as own:
                if staged is None:
                    # The batch's items run on this transaction's connection, so the pending-save
                    # check their own reads would make runs here, before any write.
                    keys = sorted({record_key(w.state, w.subject) for w in writes})
                    if await self._store.outbox_check_records(own, keys):
                        raise OutboxPending(keys)
                return await self._commit_on(own, writes, order, staged)

        return await drained(self, own_transaction)

    @staticmethod
    def _subject_sort_key(item: StateBatchWrite | StagedReplace) -> tuple[str, str, str, str, str]:
        return (item.state, item.subject.target_kind, item.subject.target_name, item.subject.kind, item.subject.key)

    async def _commit_on(
        self,
        conn: AsyncConnection[Any],
        writes: Sequence[StateBatchWrite | StagedReplace],
        order: list[int],
        staged: Sequence[StagedItemRecord] | None,
    ) -> list[ApplyResult]:
        results: dict[int, ApplyResult] = {}
        if staged is None:
            for i in order:
                results[i] = await self._dispatch(writes[i], conn)
            return [results[i] for i in range(len(writes))]
        groups: dict[tuple[str, str, str, str, str], list[int]] = {}
        for i in order:
            groups.setdefault(self._subject_sort_key(writes[i]), []).append(i)
        for indices in groups.values():
            first = writes[indices[0]]
            records = [staged[i] for i in indices]
            landed, seq = await self._store.write_projected(
                first.state,
                first.subject,
                version=records[0].version,
                base_seq=records[0].base_seq,
                document=records[-1].document,
                writes=[
                    ProjectedWrite(op_id=r.op_id, paths=r.paths, origin=r.completed_origin, ledger=r.ledger, row=r.row)
                    for r in records
                ],
                conn=conn,
            )
            if landed:
                for i in indices:
                    provisional = staged[i].provisional
                    results[i] = provisional if provisional.seq is None else replace_result(provisional, seq)
                continue
            replayed = await self._replay_subject(conn, writes, staged, indices)
            results.update(zip(indices, replayed, strict=True))
        return [results[i] for i in range(len(writes))]

    async def _dispatch(self, item: StateBatchWrite | StagedReplace, conn: AsyncConnection[Any]) -> ApplyResult:
        """Apply one item on ``conn`` through its facet door (validated per item)."""
        if isinstance(item, StagedReplace):
            record = await self.replace(item.state, item.subject, item.data, origin=item.origin, conn=conn)
            return ApplyResult(applied=True, data=record.data, seq=record.seq, skipped=[])
        if item.ops is not None:
            return await self.apply(item.state, item.subject, item.ops, op_id=item.op_id, origin=item.origin, conn=conn)
        if item.template_jq is None:
            raise AssertionError
        outcome = await self.apply_template_jq(
            item.state, item.subject, item.template_jq, item.input, op_id=item.op_id, origin=item.origin, conn=conn
        )
        return ApplyResult(applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped)

    async def _replay_subject(
        self,
        conn: AsyncConnection[Any],
        writes: Sequence[StateBatchWrite | StagedReplace],
        staged: Sequence[StagedItemRecord],
        indices: list[int],
    ) -> list[ApplyResult]:
        """Replay one subject's staged items through the apply path, validating once per staged batch.

        A save is admitted when it is written, so its replay admits a person under its erase mark
        (``admit_erasing``): the erase's drain finishes it rather than meeting a refusal.

        Each item runs unvalidated under its stage-time completed origin; after the last item of each
        batch the subject's document as it now stands is validated with the entry of the declaration
        version the replay holds locked, so the commit refuses only what one multi-op apply would.
        """
        last_of_batch = {staged[i].batch: i for i in indices}
        out: list[ApplyResult] = []
        for i in indices:
            item = writes[i]
            origin = staged[i].completed_origin
            if isinstance(item, StagedReplace):
                record = await self._replace_completed(
                    item.state, item.subject, item.data, origin=origin, conn=conn, validate=False, admit_erasing=True
                )
                result = ApplyResult(applied=True, data=record.data, seq=record.seq, skipped=[])
            elif item.ops is not None:
                result = await self._apply_completed(
                    item.state,
                    item.subject,
                    item.ops,
                    op_id=item.op_id,
                    origin=origin,
                    conn=conn,
                    validate=False,
                    admit_erasing=True,
                )
            else:
                if item.template_jq is None:
                    raise AssertionError
                outcome = await self._apply_template_jq_completed(
                    item.state,
                    item.subject,
                    item.template_jq,
                    item.input,
                    op_id=item.op_id,
                    origin=origin,
                    conn=conn,
                    validate=False,
                    admit_erasing=True,
                )
                result = ApplyResult(
                    applied=outcome.applied, data=outcome.data, seq=outcome.seq, skipped=outcome.skipped
                )
            out.append(result)
            if last_of_batch[staged[i].batch] == i:
                await self._validate_replayed(conn, item.state, item.subject, result)
        return out

    async def _validate_replayed(
        self, conn: AsyncConnection[Any], state: str, subject: StateSubject, result: ApplyResult
    ) -> None:
        document = result.data
        if document is None:
            view = await self._store.read_record_view(state, subject, conn=conn)
            if view is None:
                return
            document = view["data"]
        entry = await self._store.locked_entry(state, catalog=self._catalog, conn=conn)
        validate_document(entry.validator, document, where=_subject_where(state, subject))

    async def _projected_record_view(
        self,
        state: str,
        subject: StateSubject,
        *,
        conn: Any | None = None,
        check_outbox: bool = True,
    ) -> dict[str, Any] | None:
        """The record view a facet reader gets: the bound unit's projection, else the store's committed read.

        The ONE seam :meth:`read`, :meth:`eval_template_jq` and the update program's server-side
        record read flow through, so every facet reader honours a unit at one place. A read that
        threads a ``conn`` (an attach reconciler in its own transaction, or the commit replaying
        through the write transaction) reads the store directly — a unit is an out-of-transaction
        projection, never consulted on a transaction-bound read. A committed read waits for the
        subject's outstanding pending saves first; ``check_outbox=False`` reads back a write that
        just landed as it stands.
        """
        if conn is None:
            unit = current_state_unit()
            if unit is not None:
                view = unit.projected_view(state, subject)
                if view is not None:
                    return view
            if check_outbox:
                return await drained(self, lambda: self._store.read_record_view(state, subject))
            return await self._store.read_record_view(state, subject, check_outbox=False)
        return await self._store.read_record_view(state, subject, conn=conn)
