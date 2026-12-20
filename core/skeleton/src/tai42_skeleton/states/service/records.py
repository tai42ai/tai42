"""The record doors.

Read, replace, merge, apply, erase, fold, listing, search, the write audit page, the retention
prune, and the backup restore paths.

Every write completes its origin through the provenance chokepoint and validates the whole
document against the effective schema before it lands.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from time import monotonic
from typing import Any, Literal, get_args

from psycopg import AsyncConnection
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
from tai42_kit.states.record_validation import document_reasons

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.outbox.drain import (
    HeldMode,
    drain_for_erase,
    drain_records,
    drain_state,
    drain_state_rows,
    drained,
)
from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.paths import validate_op
from tai42_skeleton.states.service.base import _StatesServiceBase
from tai42_skeleton.states.service.rows import _page_limit, _subject_from_row
from tai42_skeleton.states.service.unit import current_state_unit
from tai42_skeleton.states.store import make_cursor, store_settings_retention
from tai42_skeleton.states.store.trace import guard_skip_rows

logger = logging.getLogger(__name__)

#: How a fold joins a subject to its survivor: ``switch`` drops the subject's record, ``merge`` fills the
#: survivor's absent top-level members from it (the survivor wins).
FoldMode = Literal["switch", "merge"]
FOLD_MODES: tuple[FoldMode, ...] = get_args(FoldMode)


def _deadline() -> float:
    """The deadline a door's drain runs to: now plus ``STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS``."""
    return monotonic() + states_settings().outbox_drain_timeout_seconds


class _RecordMixin(_StatesServiceBase):
    async def read(
        self, state: str, subject: StateSubject, *, conn: AsyncConnection[Any] | None = None
    ) -> StateRecord | None:
        """The record for ``subject`` (resolving a fold), or ``None`` when none exists.

        An unknown person or a target mismatch is a refusal, never an empty document. With ``conn``
        the read joins the caller's transaction (a attach reconciler reading its own in-flight
        merges).
        """
        self._ensure_available()
        await self._admit_subject(state, subject)
        view = await self._projected_record_view(state, subject, conn=conn)
        if view is None:
            return None
        return StateRecord(
            state=state,
            subject=subject,
            data=view["data"],
            seq=view["seq"],
            canonical_subject=view["canonical_subject"],
            folded_from=view["folded_from"],
        )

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
                view = await self.read(state, subject)
                if view is None:
                    raise AssertionError
                return view
        completed = self._complete_origin(origin)
        if conn is not None:
            return await self._replace_completed(state, subject, data, origin=completed, conn=conn)
        return await drained(self, lambda: self._replace_completed(state, subject, data, origin=completed))

    async def _replace_completed(
        self,
        state: str,
        subject: StateSubject,
        data: dict[str, Any],
        *,
        origin: CompletedOrigin,
        conn: AsyncConnection[Any] | None = None,
        validate: bool = True,
        admit_erasing: bool = False,
    ) -> StateRecord:
        """The store replace under an already-completed origin; ``validate=False`` leaves the check to the caller.

        The subject is admitted inside the write transaction from the locked declaration's kinds, so a
        replay after the state was re-declared is refused by the declaration it would land under.
        ``admit_erasing`` is the outbox replay's: a person under its erase mark is admitted.
        """

        async def _validate_subject_in_txn(subject_kinds: list[str], canonical: StateSubject) -> None:
            await self._validate_written_subject_admitted(
                subject_kinds, state, subject, canonical, admit_erasing=admit_erasing
            )

        await self._store.replace(
            state,
            subject,
            data,
            origin=origin,
            catalog=self._catalog,
            validate_subject_in_txn=_validate_subject_in_txn,
            validate=validate,
            conn=conn,
        )
        # The write just landed: read it back as it stands.
        view = await self._projected_record_view(state, subject, conn=conn, check_outbox=False)
        if view is None:
            raise AssertionError
        return StateRecord(
            state=state,
            subject=subject,
            data=view["data"],
            seq=view["seq"],
            canonical_subject=view["canonical_subject"],
            folded_from=view["folded_from"],
        )

    async def merge(
        self, state: str, subject: StateSubject, patch: dict[str, Any], *, origin: WriteOrigin
    ) -> StateRecord:
        """Shallow top-level merge ``patch`` into ``subject``'s document and return the new record.

        One ``set`` op per top-level key, applied atomically under the record lock.
        """
        self._ensure_available()
        if not isinstance(patch, dict):
            raise ValueValidationError("a merge patch must be a JSON object")
        ops = [{"op": "set", "path": [k], "value": v} for k, v in patch.items()]
        await self.apply(state, subject, ops, op_id=None, origin=origin)
        view = await self.read(state, subject)
        if view is None:
            # An empty patch touched nothing and no record exists — represent the still-empty
            # document rather than inventing a write.
            return StateRecord(state=state, subject=subject, data={}, seq=0.0, canonical_subject=subject)
        return view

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
        guarded ops land in ``skipped``. With ``conn`` the write joins the caller's transaction (a
        attach reconciler's resolution).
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
        return await drained(self, lambda: self._apply_completed(state, subject, ops, op_id=op_id, origin=completed))

    async def _apply_completed(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]],
        *,
        op_id: str | None,
        origin: CompletedOrigin,
        conn: AsyncConnection[Any] | None = None,
        validate: bool = True,
        admit_erasing: bool = False,
    ) -> ApplyResult:
        """The store apply under an already-completed origin; ``validate=False`` leaves the check to the caller.

        ``admit_erasing`` is the outbox replay's: a person under its erase mark is admitted.
        """
        if not ops:
            return ApplyResult(applied=False, data=None, seq=None, skipped=[])
        for i, op in enumerate(ops):
            validate_op(op, where=f"ops[{i}]")

        async def _validate_subject_in_txn(subject_kinds: list[str], canonical: StateSubject) -> None:
            """Refuse the subject under the declaration lock, from the row read in the write txn."""
            await self._validate_written_subject_admitted(
                subject_kinds, state, subject, canonical, admit_erasing=admit_erasing
            )

        applied, data, seq, skipped = await self._store.apply_ops(
            state,
            subject,
            ops,
            op_id=op_id,
            origin=origin,
            catalog=self._catalog,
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
        item through :meth:`apply`, a ``template_jq`` item through :meth:`apply_template_jq` (its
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
        connection stays hidden behind this seam.
        """
        self._ensure_available()
        if not writes:
            return []
        return await self._commit_writes(writes)

    async def erase(self, state: str, subject: StateSubject, *, origin: WriteOrigin) -> None:
        """Erase ``subject``'s record, recording the write."""
        self._ensure_available()
        await self._admit_subject(state, subject)
        completed = self._complete_origin(origin)
        await drained(self, lambda: self._store.erase_subject(state, subject, origin=completed))

    async def clear_subject(self, target_kind: str, target_name: str, subject_kind: str, subject_key: str) -> int:
        """Erase a subject's records across EVERY state in one transaction; records erased.

        The cross-state RTBF forget a conversation reset drives: every ``state_records`` row for
        ``(target_kind, target_name, subject_kind, subject_key)`` under every state dies with its
        aliases, each erased state auditing the delete (paths ``[[]]``). Alias-aware and
        idempotent, like :meth:`erase` but spanning every state the subject appears in rather than
        one named state — so the subject is NOT admitted against a single declaration. The
        provenance chokepoint stamps the door/actor of the erase.
        """
        self._ensure_available()
        subject = StateSubject.model_validate(
            {"target_kind": target_kind, "target_name": target_name, "kind": subject_kind, "key": subject_key}
        )
        completed = self._complete_origin(WriteOrigin())
        return await drained(self, lambda: self._store.clear_subject(subject, origin=completed))

    async def fold(
        self, state: str, subject: StateSubject, into: StateSubject, mode: str, *, origin: WriteOrigin
    ) -> dict[str, Any]:
        """Fold ``subject`` into ``into`` (``switch`` drops, ``merge`` combines; survivor wins), return the report."""
        self._ensure_available()
        if mode not in FOLD_MODES:
            raise SubjectFoldError(f"unknown fold mode {mode!r} (supported: merge, switch)")
        completed = self._complete_origin(origin)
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
        caller's transaction (a attach reconciler paging its own in-flight merges).
        """
        self._ensure_available()
        page = _page_limit(limit)
        if await self._store.declaration_version(state) is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        # A transaction-threaded page (a reconciler's own in-flight merges) is read as the transaction sees it.
        held = (
            [] if conn is not None else await drain_state(self, state, _deadline(), held="skip", scan="list_subjects")
        )
        rows = await self._store.list_subjects(state, kind=kind, limit=page, cursor=cursor, conn=conn)
        next_cursor = (
            make_cursor(
                rows[-1]["target_kind"], rows[-1]["target_name"], rows[-1]["subject_kind"], rows[-1]["subject_key"]
            )
            if len(rows) == page
            else None
        )
        return {
            "subjects": [_subject_from_row(state, r) for r in rows],
            "next_cursor": next_cursor,
            "held": [h.model_dump(mode="json") for h in held],
        }

    async def search(
        self, state: str, filters: dict[str, Any], *, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """Content search — the subjects whose record data CONTAINS ``filters``.

        ``filters`` is a JSONB containment document, matched with ``data @> filters``. A non-object
        or empty ``filters`` is a loud client error.
        """
        self._ensure_available()
        page = _page_limit(limit)
        if not isinstance(filters, dict) or not filters:
            raise ValueValidationError("search needs a non-empty filters object (a JSONB containment document)")
        if await self._store.declaration_version(state) is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        held = await drain_state(self, state, _deadline(), held="skip", scan="search")
        rows = await self._store.search_records(state, filters, limit=page, cursor=cursor)
        next_cursor = (
            make_cursor(
                rows[-1]["target_kind"], rows[-1]["target_name"], rows[-1]["subject_kind"], rows[-1]["subject_key"]
            )
            if len(rows) == page
            else None
        )
        return {
            "matches": [_subject_from_row(state, r) for r in rows],
            "next_cursor": next_cursor,
            "held": [h.model_dump(mode="json") for h in held],
        }

    async def validate_record(self, state: str, data: dict[str, Any]) -> RecordValidation:
        """Check ``data`` against ``state``'s effective schema as a write would, reporting every misfit reason.

        Uses the catalog's cached per-version validator — the SAME object a write validates with — so
        the answer matches what a store write would accept, with no schema recompile. A non-object
        ``data`` is a loud client error; an undeclared state raises :class:`StateNotFoundError`; an
        unresolvable ``$ref`` in the effective schema raises loudly.
        """
        self._ensure_available()
        if not isinstance(data, dict):
            raise ValueValidationError("a record document must be a JSON object")
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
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
        entry = await self._catalog.catalog_entry(state)
        if entry is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        held = await drain_state(self, state, _deadline(), held="skip", scan="check_records")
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
        next_cursor = (
            make_cursor(
                rows[-1]["target_kind"], rows[-1]["target_name"], rows[-1]["subject_kind"], rows[-1]["subject_key"]
            )
            if len(rows) == page
            else None
        )
        return RecordCheckPage(checked=len(rows), items=items, next_cursor=next_cursor, held=held)

    async def writes(
        self, state: str, subject: StateSubject, *, limit: int | None = None, cursor: str | None = None
    ) -> WritesPage:
        """One keyset page of ``subject``'s audit trail, newest first.

        The ``items`` (each a write with its completed origin and touched paths) and the
        ``next_cursor`` the next call pages from (the last row's id when the page is full, else
        ``None``).
        """
        self._ensure_available()
        page = _page_limit(limit)
        if cursor is not None:
            try:
                int(cursor)
            except (TypeError, ValueError):
                raise ValueValidationError(f"writes cursor must be a row id (an integer), got {cursor!r}") from None
        rows = await drained(self, lambda: self._store.writes(state, subject, limit=page, cursor=cursor))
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
                ),
                paths=[list(p) for p in (row["paths"] or [])],
            )
            for row in rows
        ]
        next_cursor = str(rows[-1]["id"]) if len(rows) == page else None
        return WritesPage(items=items, next_cursor=next_cursor)

    async def prune_expired(self) -> PruneResult:
        """The explicit retention sweep — delete every record past its state's effective retention.

        Also prunes the op-idempotency ledger past its own retention window: this externally
        scheduled sweep is the ledger's only prune, so a deployment that never runs it keeps a
        growing ``state_applied_ops`` exactly as it keeps un-pruned records. A misconfigured
        global default is refused loudly before any delete; a failing prune raises. Every state's
        pending saves are applied first; a subject held by a failed save or by a reply's
        outcome keeps its record.

        Returns the per-state record removal counts and the held saves it skipped.
        """
        self._ensure_available()
        from tai42_skeleton.states import service as _pkg

        default = _pkg.store_settings_default_retention()
        if default is not None and (isinstance(default, bool) or default < 1 or default > MAX_RETENTION_DAYS):
            raise ValueValidationError(
                f"STATES_DEFAULT_RETENTION_DAYS must be a positive integer ≤ {MAX_RETENTION_DAYS} or unset, "
                f"got {default!r}"
            )
        held_rows = []
        for state in await self._store.outbox_unapplied_states():
            held_rows.extend(await drain_state_rows(self, state, _deadline(), held="skip", scan="retention prune"))
        held_records = sorted({k for _held, row in held_rows for k in row.record_keys})
        counts = await self._store.prune_expired(default, held_record_keys=held_records)
        op_pruned = await self._store.prune_ops(store_settings_retention())
        if counts or op_pruned:
            logger.info(
                "states retention prune: deleted %d record(s) across %d state(s) and %d op-ledger row(s)",
                sum(counts.values()),
                len(counts),
                op_pruned,
            )
        return PruneResult(pruned=counts, held=[held for held, _row in held_rows])

    async def restore_records(
        self, state: str, rows: Sequence[dict[str, Any]], *, origin: WriteOrigin, overwrite: bool
    ) -> int:
        """Restore record rows for ``state`` under the completed origin, validating each row written against the schema.

        The backup section's own record-restore path (off the ``AppStates`` protocol). A record
        already stored is replaced under ``overwrite`` and left untouched, its document not
        validated, otherwise; returns the number of rows left untouched.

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
        subject_kinds = scalars[1]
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
                    f"{row.get('subject_kind')!r}/{row.get('subject_key')!r}: {exc}"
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
    ) -> int:
        """Restore subject-alias rows for ``state`` verbatim (identity, not a write).

        The backup section's restore path, off the ``AppStates`` protocol. A row whose alias or
        canonical subject is a person being erased refuses the whole restore with
        :class:`PersonErasingError`, nothing written; nothing else is checked. An alias already
        stored is replaced under ``overwrite`` and left untouched otherwise; returns the number of
        rows left untouched.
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
