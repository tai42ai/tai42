"""The record doors.

Read, replace, merge, apply, erase, fold, listing, search, the write audit page, the retention
prune, and the backup restore paths.

Every write completes its origin through the provenance chokepoint and validates the whole
document against the effective schema before it lands.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, get_args

from psycopg import AsyncConnection
from tai42_contract.ownership import OwnershipAct, PrincipalId
from tai42_contract.states.errors import (
    InvalidPathError,
    StateNotFoundError,
    SubjectFoldError,
    SubjectRefusedError,
    ValueValidationError,
)
from tai42_contract.states.models import (
    MAX_RETENTION_DAYS,
    PERSON_KIND,
    ApplyResult,
    CompletedOrigin,
    StateBatchWrite,
    StateRecord,
    StateSubject,
    WriteEntry,
    WriteOrigin,
    WritesPage,
)
from tai42_contract.states.pending import HeldPendingSave, PruneResult, RecordCheckPage
from tai42_contract.states.validation import RecordCheckItem, RecordValidation
from tai42_kit.model_refusals import refusals_text
from tai42_kit.states.apply import guard_skip_rows, validate_ops
from tai42_kit.states.record_validation import document_reasons

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import (
    HeldMode,
    drain_for_erase,
    drain_records,
    drain_state,
    drained,
)
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.gate import GatedEntries, ask_attached_templates, undeclared_refused
from tai42_skeleton.states.service.rows import _page_limit, _subject_from_row
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.states.store import make_cursor, make_row_cursor, split_row_cursor, store_settings_retention
from tai42_skeleton.states.store.restore import RestoreOutcome
from tai42_skeleton.states.store.retention import store_settings_default_retention
from tai42_skeleton.states.store.writes import DerivedOps

if TYPE_CHECKING:
    from tai42_skeleton.states.service.unit import _StateUnit

logger = logging.getLogger(__name__)

#: How a fold joins a subject to its survivor: ``switch`` drops the subject's record, ``merge`` fills the
#: survivor's absent top-level members from it (the survivor wins).
FoldMode = Literal["switch", "merge"]
FOLD_MODES: tuple[FoldMode, ...] = get_args(FoldMode)


def _deadline() -> float:
    """The deadline a door's drain runs to: now plus ``STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS``."""
    return monotonic() + states_settings().outbox_drain_timeout_seconds


def _record(state: str, subject: StateSubject, view: dict[str, Any]) -> StateRecord:
    """The record a read ``view`` holds, as ``subject`` addressed it."""
    return StateRecord(
        state=state,
        subject=subject,
        data=view["data"],
        seq=view["seq"],
        canonical_subject=view["canonical_subject"],
        folded_from=view["folded_from"],
    )


def _next_cursor(rows: Sequence[dict[str, Any]], page: int) -> str | None:
    """The cursor of the page after ``rows``, in subject order; ``None`` where they do not fill ``page``."""
    if len(rows) < page:
        return None
    last = rows[-1]
    return make_cursor(last["target_kind"], last["target_name"], last["subject_kind"], last["subject_key"])


class _RecordMixin(_StatesServiceBase):
    async def read(
        self,
        state: str,
        subject: StateSubject,
        *,
        principal: PrincipalId | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> StateRecord | None:
        """The record for ``subject`` (resolving a fold), or ``None`` when none exists.

        An unknown person or a target mismatch is a refusal, never an empty document. With ``conn``
        the read joins the caller's transaction (a attach reconciler reading its own in-flight
        merges) and asks nothing; without it the state's USE is asked of ``principal``, the acting one where
        ``None``.
        """
        self._ensure_available()
        if conn is None:
            scalars = await self._asked_scalars(state, OwnershipAct.USE, principal=principal)
            await self._validate_subject_admitted(scalars.subject_kinds, state, subject)
        else:
            await self._admit_subject(state, subject)
        view = await self._projected_record_view(state, subject, conn=conn)
        return None if view is None else _record(state, subject, view)

    async def replace(
        self,
        state: str,
        subject: StateSubject,
        data: dict[str, Any],
        *,
        origin: WriteOrigin,
        conn: AsyncConnection[Any] | None = None,
    ) -> StateRecord:
        """Replace ``subject``'s whole document with ``data`` and return the new record.

        While an out-of-transaction unit of work is bound to the caller's scope the replace
        STAGES into it rather than touching the store, so it reads back within the scope and
        rolls back with a discard — mirroring the read seam. A ``conn``-threaded call (the
        unit's own commit) writes the store directly. The subject is admitted where the write is
        decided: by the unit when it stages, else inside the write transaction under the
        declaration lock.
        """
        self._ensure_available()
        if not isinstance(data, dict):
            raise ValueValidationError("a record document must be a JSON object")
        if conn is None:
            unit = current_state_unit()
            if unit is not None:
                await unit.stage_replace(state, subject, data, origin)
                return self._staged_record(unit, state, subject)
        completed = self._complete_origin(origin)
        if conn is not None:
            return await self._replace_completed(state, subject, data, origin=completed, conn=conn)
        return await self._written(
            state,
            subject,
            lambda own, entries: self._replace_completed(
                state, subject, data, origin=completed, conn=own, entries=entries
            ),
        )

    @staticmethod
    def _staged_record(unit: _StateUnit, state: str, subject: StateSubject) -> StateRecord:
        """The record a write just staged in ``unit`` leaves."""
        view = unit.projected_view(state, subject)
        if view is None:
            raise AssertionError("a staged write projects its subject")
        return _record(state, subject, view)

    async def _written(
        self,
        state: str,
        subject: StateSubject,
        write: Callable[[AsyncConnection[Any], GatedEntries], Awaitable[StateRecord]],
    ) -> StateRecord:
        """The record ``write`` lands and reads back in one transaction, after the subject's pending saves.

        ``write`` asks the acting principal through the entries it is given; one a pending save holds up is asked
        before the save is met.
        """
        return await self._after_pending_saves(
            [record_key(state, subject)],
            lambda own: write(own, GatedEntries(self._catalog)),
            asked=[(state, None)],
        )

    async def _replace_completed(
        self,
        state: str,
        subject: StateSubject,
        data: dict[str, Any],
        *,
        origin: CompletedOrigin,
        conn: AsyncConnection[Any],
        validate: bool = True,
        admit_erasing: bool = False,
        entries: GatedEntries | None = None,
    ) -> StateRecord:
        """The store replace under an already-completed origin, and the record it leaves, on ``conn``'s transaction.

        ``validate=False`` leaves the document's check to the caller.
        The subject is admitted inside the write transaction from the locked declaration's kinds, so a
        replay after the state was re-declared is refused by the declaration it would land under.
        ``admit_erasing`` is the outbox replay's: a person under its erase mark is admitted. ``entries`` asks the
        writer; ``None``, a platform write, asks nothing.
        """

        async def _validate_subject_in_txn(subject_kinds: list[str], canonical: StateSubject) -> None:
            await self._validate_written_subject_admitted(
                subject_kinds, state, subject, canonical, admit_erasing=admit_erasing
            )

        with undeclared_refused(state, entries):
            await self._store.replace(
                state,
                subject,
                data,
                origin=origin,
                catalog=entries or self._catalog,
                validate_subject_in_txn=_validate_subject_in_txn,
                validate=validate,
                conn=conn,
            )
        return _record(state, subject, await self._store.read_record_view(state, subject, conn=conn))

    async def merge(
        self, state: str, subject: StateSubject, patch: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Shallow top-level merge ``patch`` into ``subject``'s document and return the new record.

        One ``set`` op per top-level key, applied atomically under the record lock. An empty patch
        writes nothing and answers the record as it is, an empty one where there is none.
        """
        self._ensure_available()
        if not isinstance(patch, dict):
            raise ValueValidationError("a merge patch must be a JSON object")
        ops = [{"op": "set", "path": [k], "value": v} for k, v in patch.items()]
        if not ops:
            record = await self.read(state, subject)
            return (
                StateRecord(state=state, subject=subject, data={}, seq=0.0, canonical_subject=subject)
                if record is None
                else record
            )
        unit = current_state_unit()
        if unit is not None:
            await self.apply(state, subject, ops, op_id=None, origin=origin)
            return self._staged_record(unit, state, subject)
        completed = self._complete_origin(origin)

        async def merged(conn: AsyncConnection[Any], entries: GatedEntries) -> StateRecord:
            await self._apply_completed(state, subject, ops, op_id=None, origin=completed, conn=conn, entries=entries)
            return _record(state, subject, await self._store.read_record_view(state, subject, conn=conn))

        return await self._written(state, subject, merged)

    async def apply(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]],
        *,
        op_id: str | None,
        origin: WriteOrigin,
        conn: AsyncConnection[Any] | None = None,
    ) -> ApplyResult:
        """Apply an op batch to ``subject``'s document under the effective schema.

        Refuses a composing-path shape violation before the ledger insert, stamps ``_trace`` under a
        traced attach, and records one write row. A replayed ``op_id`` returns ``applied=False``;
        guarded ops land in ``skipped``. With ``conn`` the write joins the caller's transaction (an
        attach reconciler's write).
        """
        self._ensure_available()
        if not isinstance(ops, list):
            raise InvalidPathError("ops must be a list of operations")
        if not ops:
            return ApplyResult(applied=False, data=None, seq=None, skipped=[])
        if conn is None:
            unit = current_state_unit()
            if unit is not None:
                # An out-of-transaction unit is bound to the caller's scope: stage the write into it
                # (read-your-writes within the scope, a discard that truly discards, ordered replay at
                # commit) rather than touching the store, mirroring the read seam. A ``conn``-threaded
                # call (the unit's own commit) falls through to the direct store write below.
                staged = await unit.stage(
                    [StateBatchWrite(state=state, subject=subject, ops=ops, op_id=op_id, origin=origin)]
                )
                return staged[0]
        completed = self._complete_origin(origin)
        if conn is not None:
            return await self._apply_completed(state, subject, ops, op_id=op_id, origin=completed, conn=conn)
        return await drained(
            self,
            lambda: self._apply_completed(
                state, subject, ops, op_id=op_id, origin=completed, entries=GatedEntries(self._catalog)
            ),
        )

    async def _apply_completed(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]] | DerivedOps,
        *,
        op_id: str | None,
        origin: CompletedOrigin,
        conn: AsyncConnection[Any] | None = None,
        validate: bool = True,
        admit_erasing: bool = False,
        entries: GatedEntries | None = None,
    ) -> ApplyResult:
        """The store apply under an already-completed origin; ``validate=False`` leaves the check to the caller.

        ``admit_erasing`` is the outbox replay's: a person under its erase mark is admitted. ``entries`` asks the
        writer; ``None``, a platform write, asks nothing.
        """
        if not ops:
            return ApplyResult(applied=False, data=None, seq=None, skipped=[])
        if not isinstance(ops, DerivedOps):
            validate_ops(ops)

        async def _validate_subject_in_txn(subject_kinds: list[str], canonical: StateSubject) -> None:
            """Refuse the subject under the declaration lock, from the row read in the write txn."""
            await self._validate_written_subject_admitted(
                subject_kinds, state, subject, canonical, admit_erasing=admit_erasing
            )

        with undeclared_refused(state, entries):
            applied, data, seq, skipped = await self._store.apply_ops(
                state,
                subject,
                ops,
                op_id=op_id,
                origin=origin,
                catalog=entries or self._catalog,
                validate_subject_in_txn=_validate_subject_in_txn,
                validate=validate,
                conn=conn,
            )
        return ApplyResult(
            applied=applied,
            data=data,
            seq=seq,
            skipped=guard_skip_rows(skipped),
        )

    async def apply_batch(self, writes: list[StateBatchWrite]) -> list[ApplyResult]:
        """Apply an ordered write set as ONE transaction, one :class:`ApplyResult` per item in input order.

        Opens ``store.begin()`` ONCE and dispatches each item on the shared connection — an ``ops``
        item as :meth:`apply` writes it, a ``template_jq`` item as :meth:`apply_template_jq` does (its
        outcome mapped onto the item's :class:`ApplyResult`) — so items on one subject read each
        other's uncommitted writes in the order they are applied. Items are applied STABLY sorted by
        ``(state, subject)`` so two concurrent multi-state batches take the per-declaration locks in
        one order rather than opposing (defensive: a subject write takes FOR SHARE, which never
        conflicts with FOR SHARE, but a concurrent fold/attach holds FOR UPDATE); items sharing a
        ``(state, subject)`` keep their input order, so a subject's writes still land as authored, and
        the returned list is in the caller's input order regardless. Any item that raises propagates
        out of the transaction, rolling the WHOLE batch back — no partial write survives, loud.
        ``op_id`` idempotency holds per item (a replayed key returns ``applied=False`` while its
        siblings land). An empty list returns ``[]`` without opening a transaction; the transaction's
        connection stays hidden behind this seam. Each item's state is asked of the item's ``principal``.
        """
        self._ensure_available()
        if not writes:
            return []
        return await self._commit_batch(writes)

    async def erase(self, state: str, subject: StateSubject, *, origin: WriteOrigin) -> None:
        """Erase ``subject``'s record, recording the write; what the ambient unit staged is saved first."""
        self._ensure_available()
        scalars = await self._used_scalars(state, [None])
        await self._validate_subject_admitted(scalars.subject_kinds, state, subject)
        await self._land_staged()
        completed = self._complete_origin(origin)
        await drained(self, lambda: self._store.erase_subject(state, subject, origin=completed))

    async def _land_staged(self) -> None:
        """Save what the ambient unit has staged and apply it.

        An act that removes or moves a record calls it first: a copy the unit kept would be written
        back over that act at the unit's commit.
        """
        unit = current_state_unit()
        keys = [] if unit is None else unit.staged_record_keys()
        if unit is not None and keys:
            await unit.save_staged()
            await drain_records(self, keys, _deadline())

    async def clear_subject(self, target_kind: str, target_name: str, subject_kind: str, subject_key: str) -> int:
        """Erase a subject's records across EVERY state in one transaction; records erased.

        The cross-state RTBF forget a conversation reset drives: every ``state_records`` row for
        ``(target_kind, target_name, subject_kind, subject_key)`` under every state dies with its
        aliases, each erased state auditing the delete (paths ``[[]]``). Alias-aware and
        idempotent, like :meth:`erase` but spanning every state the subject appears in rather than
        one named state — so the subject is NOT admitted against a single declaration. The
        provenance chokepoint stamps the door/actor of the erase. What the ambient unit staged is saved
        first.
        """
        self._ensure_available()
        subject = StateSubject.model_validate(
            {"target_kind": target_kind, "target_name": target_name, "kind": subject_kind, "key": subject_key}
        )
        completed = self._complete_origin(WriteOrigin())
        await self._land_staged()
        return await drained(self, lambda: self._store.clear_subject(subject, origin=completed))

    async def fold(
        self, state: str, subject: StateSubject, into: StateSubject, mode: str, *, origin: WriteOrigin
    ) -> dict[str, Any]:
        """Fold ``subject`` into ``into`` (``switch`` drops, ``merge`` combines; survivor wins), return the report.

        What the ambient unit staged is saved first.
        """
        self._ensure_available()
        if mode not in FOLD_MODES:
            raise SubjectFoldError(f"unknown fold mode {mode!r} (supported: merge, switch)")
        await self._used_scalars(state, [None])
        completed = self._complete_origin(origin)
        await self._land_staged()
        # A fold rewrites the subjects' identity: both subjects' pending saves land first, and a
        # held one refuses the fold. The fold re-checks under its declaration lock.
        await drain_records(self, [record_key(state, subject), record_key(state, into)], _deadline())

        async def _validate_subjects_in_txn(subject_kinds: list[str], canonical_into: StateSubject) -> None:
            """Admit both subjects and ``into``'s canonical, under the declaration lock and their person gates."""
            await self._validate_subject_admitted(subject_kinds, state, subject)
            await self._validate_written_subject_admitted(subject_kinds, state, into, canonical_into)

        return await self._store.fold_subject(
            state,
            subject,
            into,
            mode,
            origin=completed,
            catalog=self._catalog,
            validate_subjects_in_txn=_validate_subjects_in_txn,
        )

    async def list_subjects(
        self,
        state: str,
        *,
        kind: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        conn: AsyncConnection[Any] | None = None,
    ) -> dict[str, Any]:
        """One keyset page of a state's subjects, ordered by the full subject identity.

        The order is ``(target_kind, target_name, kind, key)``. With ``conn`` the read joins the
        caller's transaction (a attach reconciler paging its own in-flight merges) and asks nothing.
        """
        self._ensure_available()
        page = _page_limit(limit)
        if conn is None:
            await self._asked_scalars(state, OwnershipAct.USE)
        # A transaction-threaded page (a reconciler's own in-flight merges) is read as the transaction sees it.
        held = (
            [] if conn is not None else await drain_state(self, state, _deadline(), held="skip", scan="list_subjects")
        )
        rows = await self._store.list_subjects(state, kind=kind, limit=page, cursor=cursor, conn=conn)
        return {
            "subjects": [_subject_from_row(state, r) for r in rows],
            "next_cursor": _next_cursor(rows, page),
            "held": [h.model_dump(mode="json") for h in held],
        }

    async def search(
        self, state: str, filters: dict[str, Any], *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """Content search — the subjects whose record data CONTAINS ``filters``.

        ``filters`` is a JSONB containment document, matched with ``data::jsonb @> filters``. A
        non-object or empty ``filters`` is a loud client error.
        """
        self._ensure_available()
        page = _page_limit(limit)
        if not isinstance(filters, dict) or not filters:
            raise ValueValidationError("search needs a non-empty filters object (a JSONB containment document)")
        await self._asked_scalars(state, OwnershipAct.USE)
        held = await drain_state(self, state, _deadline(), held="skip", scan="search")
        rows = await self._store.search_records(state, filters, limit=page, cursor=cursor)
        return {
            "matches": [_subject_from_row(state, r) for r in rows],
            "next_cursor": _next_cursor(rows, page),
            "held": [h.model_dump(mode="json") for h in held],
        }

    async def validate_record(self, state: str, data: dict[str, Any]) -> RecordValidation:
        """Check ``data`` against ``state``'s effective schema as a write would, reporting every misfit reason.

        Uses the catalog's cached per-version validator — the SAME object a write validates with — so
        the answer matches what a store write would accept, with no schema recompile. A non-object
        ``data`` is a loud client error; an unresolvable ``$ref`` in the effective schema raises loudly.
        """
        self._ensure_available()
        if not isinstance(data, dict):
            raise ValueValidationError("a record document must be a JSON object")
        entry = await self._asked_entry(state, OwnershipAct.USE)
        await ask_attached_templates(entry)
        reasons = document_reasons(entry.validator, data)
        return RecordValidation(fits=not reasons, reasons=reasons)

    async def check_records(
        self, state: str, *, kind: str | None = None, limit: int | None = None, cursor: str | None = None
    ) -> RecordCheckPage:
        """One keyset page of ``state``'s stored records checked against its current effective schema.

        Reads one keyset page (optionally one ``kind``) through the catalog's cached per-version
        validator, returning ONLY the records that do not fit in ``items`` while ``checked`` reports
        how many the page read. Pages like :meth:`list_subjects`; a save held by a failed save or by
        a reply's outcome is skipped and named in ``held`` (the check serves over committed records).
        """
        self._ensure_available()
        page = _page_limit(limit)
        await self._used_scalars(state, [None])
        held = await drain_state(self, state, _deadline(), held="skip", scan="check_records")
        # The drain may wait long: the schema is the one standing when the page is read.
        entry = await self._require_declaration(state)
        rows = await self._store.list_records(state, kind=kind, limit=page, cursor=cursor)
        items = [
            RecordCheckItem(
                subject=StateSubject(
                    target_kind=row["target_kind"],
                    target_name=row["target_name"],
                    kind=row["subject_kind"],
                    key=row["subject_key"],
                ),
                updated_at=row["updated_at"],
                reasons=reasons,
            )
            for row in rows
            if (reasons := document_reasons(entry.validator, row["data"]))
        ]
        return RecordCheckPage(checked=len(rows), items=items, next_cursor=_next_cursor(rows, page), held=held)

    async def writes(
        self, state: str, subject: StateSubject, *, limit: int | None = None, cursor: str | None = None
    ) -> WritesPage:
        """One keyset page of ``subject``'s audit trail, newest first.

        The ``items`` (each a write with its completed origin and touched paths) and the
        ``next_cursor`` the next call pages from (the last row's place when the page is full, else
        ``None``).
        """
        self._ensure_available()
        page = _page_limit(limit)
        before = None if cursor is None else split_row_cursor(cursor)
        await self._asked_scalars(state, OwnershipAct.USE)
        rows = await drained(self, lambda: self._store.writes(state, subject, limit=page, before=before))
        items = [
            WriteEntry(
                seq=row["seq"] if row["seq"] is not None else 0.0,
                at=row["at"],
                origin=CompletedOrigin(
                    consumer=row["consumer"],
                    meta=row["meta"],
                    run_id=row["run_id"],
                    op_id=row["op_id"],
                    door=row["door"],
                    actor=row["actor"],
                    turn_id=row["turn_id"],
                    inbound_id=row["inbound_id"],
                ),
                paths=[list(p) for p in (row["paths"] or [])],
            )
            for row in rows
        ]
        next_cursor = make_row_cursor(rows[-1]["id"]) if len(rows) == page else None
        return WritesPage(items=items, next_cursor=next_cursor)

    async def prune_expired(self) -> PruneResult:
        """The explicit retention sweep — delete every record past its state's effective retention.

        Also prunes the op-idempotency ledger past its own retention window: this externally
        scheduled sweep alone prunes it by age, so a deployment that never runs it keeps a
        growing ``state_applied_ops`` exactly as it keeps un-pruned records. A misconfigured
        global default is refused loudly before any delete; a failing prune raises. Every state's
        pending saves are applied first; a record that a save not yet applied writes is kept, a parked
        save's is not.

        Returns the per-state record removal counts and the held saves it skipped.
        """
        self._ensure_available()
        default = store_settings_default_retention()
        if default is not None and (isinstance(default, bool) or default < 1 or default > MAX_RETENTION_DAYS):
            raise ValueValidationError(
                f"STATES_DEFAULT_RETENTION_DAYS must be a positive integer ≤ {MAX_RETENTION_DAYS} or unset, "
                f"got {default!r}"
            )
        held: list[HeldPendingSave] = []
        for state in await self._store.outbox_unapplied_states():
            held.extend(await drain_state(self, state, _deadline(), held="skip", scan="retention prune"))
        counts = await self._store.prune_expired(default)
        op_pruned = await self._store.prune_ops(store_settings_retention())
        if counts or op_pruned:
            logger.info(
                "states retention prune: deleted %d record(s) across %d state(s) and %d op-ledger row(s)",
                sum(counts.values()),
                len(counts),
                op_pruned,
            )
        return PruneResult(pruned=counts, held=held)

    async def restore_records(
        self, state: str, rows: Sequence[dict[str, Any]], *, origin: WriteOrigin, overwrite: bool
    ) -> RestoreOutcome:
        """Restore record rows for ``state`` under the completed origin, validating each row written against the schema.

        The backup section's own record-restore path (off the ``AppStates`` protocol). A record
        already stored is replaced under ``overwrite`` and left untouched, its document not
        validated, otherwise. A row whose subject is merged into another is refused alone and named in
        the outcome.

        EVERY row's subject is validated (declared kind, non-empty key, and — for kind
        ``person`` — a known person of the row's target) through the declaration's admission check
        BEFORE any write; a refusal names the offending row index and its subject and
        nothing is written, so a restore never lands records under an undeclared kind or an
        unknown person.
        """
        self._ensure_available()
        from pydantic import ValidationError

        scalars = await self._store.declaration_scalars(state)
        if scalars is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        subject_kinds = scalars.subject_kinds
        row_list = list(rows)
        for index, row in enumerate(row_list):
            try:
                subject = StateSubject(
                    target_kind=row["target_kind"],
                    target_name=row["target_name"],
                    kind=row["subject_kind"],
                    key=row["subject_key"],
                )
            except ValidationError as exc:
                raise SubjectRefusedError(
                    f"restore row {index}: malformed subject "
                    f"{row.get('target_kind')!r}/{row.get('target_name')!r}/"
                    f"{row.get('subject_kind')!r}/{row.get('subject_key')!r}: {refusals_text(StateSubject, exc)}"
                ) from exc
            try:
                await self._validate_subject_admitted(subject_kinds, state, subject)
            except SubjectRefusedError as exc:
                raise SubjectRefusedError(f"restore row {index}: {exc}") from exc
        completed = self._complete_origin(origin)
        # A restore must not interleave with a held save it would overwrite.
        await drain_state(self, state, _deadline(), held="raise", scan="restore")
        return await self._store.restore_records(
            state,
            row_list,
            origin=completed,
            catalog=self._catalog,
            admit_persons_in_txn=self._admit_persons,
            overwrite=overwrite,
        )

    async def drain_pending_saves(self, state: str, *, held: HeldMode, scan: str) -> list[HeldPendingSave]:
        """Apply ``state``'s pending saves; meet each held save per ``held`` (raise/skip/count)."""
        self._ensure_available()
        return await drain_state(self, state, _deadline(), held=held, scan=scan)

    async def drain_saves_for_erase(
        self, target_kind: str, target_name: str, subjects: Sequence[tuple[str, str]]
    ) -> list[str]:
        """Finish the pending saves on the ``(kind, key)`` subjects an erase under one target clears.

        The lines naming the saves that cannot finish.
        """
        self._ensure_available()
        return await drain_for_erase(self, target_kind, target_name, subjects, _deadline())

    async def restore_aliases(
        self, state: str, rows: Sequence[dict[str, Any]], *, origin: WriteOrigin, overwrite: bool
    ) -> RestoreOutcome:
        """Restore the merge links of ``state`` (identity, not a write).

        The backup section's restore path, off the ``AppStates`` protocol. Every link is stored
        pointing straight at the subject that survives, those already stored included. A link over a
        subject with a record of its own, or one that would point a subject at itself, is refused alone
        and named in the outcome. A row whose alias or canonical subject is a person being erased refuses
        the whole restore with :class:`PersonErasingError`, nothing written. An alias already stored is
        replaced under ``overwrite`` and skipped otherwise.
        """
        self._ensure_available()
        return await self._store.restore_aliases(
            state, list(rows), admit_persons_in_txn=self._refuse_erasing_persons, overwrite=overwrite
        )

    async def settle_person_writes(self, target_kind: str, target_name: str, person_id: str) -> None:
        """Wait out every write on the ``person`` subject ``person_id`` that took its person gate before this call.

        The erase calls it after its erase mark: every such write has then landed or is a pending
        save, and every later one is refused by the mark. A wait past the outbox drain bound raises
        :class:`UnavailableError`, retriable.
        """
        self._ensure_available()
        subject = StateSubject.model_validate(
            {"target_kind": target_kind, "target_name": target_name, "kind": PERSON_KIND, "key": person_id}
        )
        await self._store.settle_person_writes(subject, timeout_seconds=states_settings().outbox_drain_timeout_seconds)
