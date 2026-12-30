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

from tai42_contract.states.errors import InvalidPathError, StateNotFoundError
from tai42_contract.states.models import ApplyResult, StateSubject, UnitCommitResult
from tai42_contract.states.unit import StateUnitClosedError, StateUnitSaveFailedError
from tai42_contract.tools import RetryLevel
from tai42_kit.states.apply import apply_ops as apply_path_ops
from tai42_kit.states.apply import guard_skip_rows, partition_guarded, validate_ops
from tai42_kit.states.record_validation import validate_document
from tai42_kit.utils.data import current_user
from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.states.outbox.calls import deferred_call_kind
from tai42_skeleton.states.outbox.drain import drained
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.models import OutboxCall, OutboxItem, OutboxSubject
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.gate import absent_state, ask_record_use
from tai42_skeleton.states.service.outcome_hold import OutcomeHold
from tai42_skeleton.states.service.staging import (
    RecordName,
    StagedItemRecord,
    StagedReplace,
    outbox_item,
    record_name,
    subject_where,
)
from tai42_skeleton.states.service.write_set_commit import _WriteSetCommitMixin
from tai42_skeleton.states.store.trace import _refuse_composing_shape, stamp_trace, trace_stamp

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from tai42_contract.ownership import PrincipalId
    from tai42_contract.states.models import StateBatchWrite, WriteOrigin

    from tai42_skeleton.states.store.base import ApplyEntry

logger = logging.getLogger(__name__)

# The smallest gap the provisional sequence advances by, so two staged writes are strictly
# ordered even inside one wall-clock tick — enough for a reader ordering staged writes.
_SEQ_EPSILON = 1e-6

_ApplyContext = tuple[int, list[str], "ApplyEntry"]


# The ambient unit of work bound to the caller's scope. Homed here (not the kit) because only the
# skeleton's own facet reads consult it; a door outside any unit reads ``None`` and writes straight to the store.
_current_state_unit: ContextVar[_StateUnit | None] = ContextVar("tai42_states_unit", default=None)


def current_state_unit() -> _StateUnit | None:
    """The unit of work bound to the caller's scope, or ``None`` outside one."""
    return _current_state_unit.get()


class _StateUnit:
    """The staging + projection state of one open unit of work.

    Holds the ordered staged writes with their stage records, the projected document of each record
    and its provisional sequence, the base committed view read once per touched record, the record each
    name addresses (so the names of one merged record share one copy), the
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
        self._staged_op_ids: set[tuple[RecordName, str]] = set()
        # The record each name addresses, by the name of its surviving subject; every map below is keyed on it.
        self._names: dict[RecordName, RecordName] = {}
        self._base: dict[RecordName, dict[str, Any]] = {}
        self._contexts: dict[str, _ApplyContext] = {}
        self._projected: dict[RecordName, dict[str, Any]] = {}
        self._proj_seq: dict[RecordName, float] = {}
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

    # -- projection-served read (consulted by the facet's readers) -----------
    def projected_view(self, state: str, subject: StateSubject) -> dict[str, Any] | None:
        """The projected read view for ``subject``, or ``None`` when the unit has staged nothing for it.

        ``None`` sends the reader to the store's committed document; a value is the committed
        document overlaid with this unit's staged deltas, on the provisional sequence.
        """
        key = self._names.get(record_name(state, subject))
        if key is None or key not in self._projected:
            return None
        base = self._base[key]
        return {
            "data": self._projected[key],
            "seq": self._proj_seq[key],
            "canonical_subject": base["canonical_subject"],
            "folded_from": base["folded_from"],
        }

    def staged_record_keys(self) -> list[str]:
        """The record keys of the subjects the unit holds staged writes on."""
        return sorted({record_key(write.state, write.subject) for write in self._staged})

    # -- staging -------------------------------------------------------------
    async def stage(
        self, writes: list[StateBatchWrite], *, on_outcome: Sequence[StateBatchWrite] = ()
    ) -> list[ApplyResult]:
        """Project ``writes`` as one batch and hold ``on_outcome`` for the turn's reply; all or nothing.

        Each touched subject's document is validated once. The hold runs last and changes nothing
        until every held write is validated, so a refused hold leaves only the projection to roll back.
        The use of each state, and of its templates, is asked first, once of each distinct principal of the set.
        """
        async with self._staging:
            self._ensure_open()
            snapshot = self._snapshot()
            batch = self._next_batch()
            try:
                for state, principal in dict.fromkeys((w.state, w.principal) for w in [*writes, *on_outcome]):
                    await self._ask(state, principal)
                out: list[ApplyResult] = []
                touched: dict[RecordName, tuple[str, StateSubject]] = {}
                for item in writes:
                    record = await self._stage_one(item, batch)
                    self._staged.append(item)
                    self._records.append(record)
                    out.append(record.provisional)
                    if record.applied_ops:
                        touched[self._names[record_name(item.state, item.subject)]] = (item.state, item.subject)
                for key, (state, subject) in touched.items():
                    _version, _kinds, entry = await self._apply_context(state)
                    validate_document(entry.validator, self._projected[key], where=subject_where(state, subject))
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
                await self._ask(state, None)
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

    async def _ask(self, state: str, principal: PrincipalId | None) -> None:
        """Ask the use of ``state``, templates included, of ``principal``, the acting one where ``None``."""
        try:
            version, _kinds, _entry = await self._apply_context(state)
        except StateNotFoundError as exc:
            raise absent_state(state, principal) from exc
        entry = await self._service._catalog.catalog_entry_at(state, version)
        if entry is None:
            raise absent_state(state, principal)
        await ask_record_use(state, entry, principal=principal)

    async def _base_view(self, state: str, subject: StateSubject) -> tuple[RecordName, dict[str, Any]]:
        """The key and the committed view of the record ``subject`` addresses, both read once per record."""
        key = self._names.get(record_name(state, subject))
        if key is None:
            # Direct store read — the unit's own base is the store's committed document, never its
            # own projection (which is what the reader chokepoint would serve). An outstanding
            # pending save on the subject is applied first, so the base is the latest committed one.
            view = await drained(self._service, lambda: self._service._store.read_record_view(state, subject))
            key = record_name(state, view["canonical_subject"])
            for name in (subject, view["canonical_subject"], *view["folded_from"]):
                self._names.setdefault(record_name(state, name), key)
            self._base.setdefault(key, view)
        return key, self._base[key]

    async def _stage_one(self, item: StateBatchWrite, batch: int) -> StagedItemRecord:
        _version, subject_kinds, _entry = await self._apply_context(item.state)
        await self._service._validate_subject_admitted(subject_kinds, item.state, item.subject)
        # The base the commit compares against is read before a program reads the record, so a write landing between
        # the two moves the base and the commit runs the program again over it.
        key, base = await self._base_view(item.state, item.subject)
        ops = item.ops
        if ops is not None:
            if not isinstance(ops, list):
                raise InvalidPathError("ops must be a list of operations")
            validate_ops(ops)
        # A staged replay runs no program and changes no projection — the ledger answers the same at commit.
        if ops != [] and item.op_id is not None:
            canonical = base["canonical_subject"]
            if (key, item.op_id) in self._staged_op_ids or await self._service._store.op_applied(
                item.state, canonical, item.op_id
            ):
                return await self._project(item, [], batch)
        if ops is None:
            if item.template_jq is None:
                raise AssertionError
            ops = await self._service._resolve_template_jq_ops(item.state, item.subject, item.template_jq, item.input)
            validate_ops(ops)
        return await self._project(item, ops, batch)

    async def _project(self, item: StateBatchWrite, ops: list[dict[str, Any]], batch: int) -> StagedItemRecord:
        """Project one staged write onto the subject's document (no schema check: the batch checks it once).

        No ``ops`` is a write that changes nothing and answers unapplied.
        """
        version, _kinds, entry = await self._apply_context(item.state)
        key, base = await self._base_view(item.state, item.subject)
        base_seq = base["seq"]
        completed = self._service._complete_origin(item.origin)

        def record(result: ApplyResult, *, applied_ops: list[dict[str, Any]], ledger: bool) -> StagedItemRecord:
            return StagedItemRecord(
                applied_ops=applied_ops,
                paths=[list(op.get("path") or []) for op in applied_ops],
                op_id=item.op_id,
                batch=batch,
                completed_origin=completed,
                current_user=current_user(),
                canonical=base["canonical_subject"],
                ledger=ledger,
                row=bool(applied_ops),
                version=version,
                base_seq=base_seq,
                document=self._projected.get(key),
                provisional=result,
            )

        if not ops:
            unapplied = ApplyResult(applied=False, data=None, seq=None, skipped=[])
            return record(unapplied, applied_ops=[], ledger=False)
        op_id = item.op_id
        current = self._projected.get(key)
        if current is None:
            current = base["data"] if base["data"] is not None else {}
        # The composing-shape refusal, guard partition, trace stamp and pure op engine — the same
        # applier the persisted write path runs, so the projection matches the commit.
        _refuse_composing_shape(ops, entry.regime_paths)
        applied_ops, guard_skipped = partition_guarded(current, ops)
        skipped = guard_skip_rows(guard_skipped)
        if op_id is not None:
            self._staged_op_ids.add((key, op_id))
        ledger = op_id is not None
        if not applied_ops:
            if base_seq is not None or key in self._projected:
                seq = self._proj_seq.get(key, base_seq if base_seq is not None else 0.0)
                return record(
                    ApplyResult(applied=True, data=current, seq=seq, skipped=skipped), applied_ops=[], ledger=ledger
                )
            return record(
                ApplyResult(applied=True, data=None, seq=None, skipped=skipped), applied_ops=[], ledger=ledger
            )
        if entry.traced_paths:
            applied_ops = stamp_trace(applied_ops, entry.traced_paths, trace_stamp(completed))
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
        validate_document(entry.validator, item.data, where=subject_where(item.state, item.subject))
        key, base = await self._base_view(item.state, item.subject)
        base_seq = base["seq"]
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
            current_user=current_user(),
            canonical=base["canonical_subject"],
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
    async def defer_call(
        self, tool: str, arguments: dict[str, Any], *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> None:
        """Stage a call of ``tool`` with ``arguments``, at ``retry``, to run after the unit's pending save applies.

        The registered ``tool`` call kind captures it with the caller's identity, state context,
        run attribution, trace and the records it runs under; it is dropped with the unit on discard.
        """
        async with self._staging:
            self._ensure_open()
            payload = await deferred_call_kind("tool").capture(tool, arguments, retry=retry)
            self._calls.append(OutboxCall(kind="tool", target=tool, payload=payload))

    # -- calls held for the reply's outcome ----------------------------------
    async def defer_call_on_outcome(
        self, tool: str, arguments: dict[str, Any], *, retry: RetryLevel = RetryLevel.NEVER_REACHED
    ) -> None:
        """Capture a call of ``tool`` with ``arguments`` to run when this turn's reply reaches its first status.

        It runs at ``retry``, that status handed in the arguments under ``status``. Captured as :meth:`defer_call`
        captures; dropped with the unit on discard; written at commit, in the pending save's transaction.
        """
        async with self._staging:
            self._ensure_open()
            await self._outcome.hold_call(tool, arguments, retry=retry)

    # -- commit / discard ----------------------------------------------------
    def pending_save(self) -> tuple[list[OutboxItem], list[OutboxSubject], list[OutboxCall], list[ApplyResult]]:
        """The unit's staging as one pending save: its items, subjects and calls, and the provisional results.

        Each name a write used is a subject of its own, carrying the document its record ends at.
        """
        items = [outbox_item(write, record) for write, record in zip(self._staged, self._records, strict=True)]
        subjects: dict[RecordName, OutboxSubject] = {}
        for write, record in zip(self._staged, self._records, strict=True):
            name = record_name(write.state, write.subject)
            key = self._names[name]
            subjects[name] = OutboxSubject(
                state=write.state,
                subject=write.subject,
                canonical=record.canonical,
                aliases=list(self._base[key]["folded_from"]),
                base_seq=record.base_seq,
                declaration_version=record.version,
                projected=self._projected.get(key),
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
        self._names.clear()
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
            "names": dict(self._names),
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
        self._names = snapshot["names"]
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


class _UnitMixin(_WriteSetCommitMixin):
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
        return await self._store.write_set_recorded(set_key)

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

    async def _projected_record_view(
        self,
        state: str,
        subject: StateSubject,
        *,
        conn: Any | None = None,
    ) -> dict[str, Any] | None:
        """The record view a facet reader gets: the bound unit's projection, else the store's committed read.

        The ONE seam :meth:`read`, :meth:`eval_template_jq` and the update program's server-side
        record read flow through, so every facet reader honours a unit at one place. A read that
        threads a ``conn`` (an attach reconciler in its own transaction, or the commit replaying
        through the write transaction) reads the store directly — a unit is an out-of-transaction
        projection, never consulted on a transaction-bound read. A committed read waits for the
        subject's outstanding pending saves first. ``None`` where there is no record.
        """
        if conn is None:
            unit = current_state_unit()
            staged = None if unit is None else unit.projected_view(state, subject)
            if staged is not None:
                return staged
            view = await drained(self, lambda: self._store.read_record_view(state, subject))
        else:
            view = await self._store.read_record_view(state, subject, conn=conn)
        return None if view["data"] is None else view
