"""The ``state_outbox`` table — the statements the outbox's writers, readers and doors run.

The enqueue, the applier, the drains, the outcome release, the sweep and the operator doors run here.

Composed into :class:`~tai42_skeleton.states.store.store.PostgresStatesStore`, so every statement runs on
the records' database through the store's own connection seam: the apply of a row's records and
the row's removal commit in ONE transaction.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Json

from tai42_skeleton.states.gone_state import gone_state
from tai42_skeleton.states.store.base import _StoreBase
from tai42_skeleton.states.store.person_gate import PersonAdmission, lock_person_gates_shared

from .keys import subject_of_record_key
from .models import OutboxCall, OutboxItem, OutboxRow, OutboxSubject, PendingSavesFilter
from .predicates import CALLS_CLAIMABLE as _CALLS_CLAIMABLE
from .predicates import DUE as _DUE
from .predicates import HELD as _HELD
from .predicates import lease_ahead as _lease_ahead
from .predicates import outstanding_for as _outstanding_for
from .predicates import outstanding_or_parked_for as _outstanding_or_parked_for
from .predicates import own_turn as _own_turn
from .predicates import pending_save_on as _pending_save_on
from .predicates import unapplied_for as _unapplied_for

_COLUMNS = sql.SQL(
    "id, status, record_keys, subject_keys, targets, states, run_id, trace_id, parent_span_id, records, subjects, "
    "calls, calls_done, attempts, next_attempt_at, claimed_by, lease_until, last_error, failed_phase, created_at, "
    "applicable_at, records_applied_at, failed_at, turn_id, landed_status"
)

# Seconds until a row's next attempt, on the database's clock: NULL when no backoff is set, negative once it is due.
_RETRY_IN = sql.SQL("extract(epoch FROM next_attempt_at - clock_timestamp())::float8 AS retry_in")

_ROW_AND_DUE = sql.SQL("SELECT {columns}, {due} AS due, {retry_in} FROM state_outbox WHERE id = %s").format(
    columns=_COLUMNS, due=_DUE, retry_in=_RETRY_IN
)


def _within(states: Collection[str] | None) -> tuple[sql.SQL, list[Any]]:
    """The predicate keeping the rows that write a state, and none outside ``states``, with its parameters."""
    if states is None:
        return sql.SQL("TRUE"), []
    return sql.SQL("states <> '{}' AND states <@ %s::text[]"), [sorted(states)]


def outbox_row(row: dict[str, Any]) -> OutboxRow:
    """An :class:`OutboxRow` from a fetched ``state_outbox`` row."""
    return OutboxRow(
        id=int(row["id"]),
        status=row["status"],
        record_keys=list(row["record_keys"]),
        subject_keys=list(row["subject_keys"]),
        targets=list(row["targets"]),
        states=list(row["states"]),
        run_id=row["run_id"],
        trace_id=row["trace_id"],
        parent_span_id=row["parent_span_id"],
        records=[OutboxItem.model_validate(item) for item in row["records"]],
        subjects=[OutboxSubject.model_validate(item) for item in row["subjects"]],
        calls=[OutboxCall.model_validate(item) for item in row["calls"]],
        calls_done=int(row["calls_done"]),
        attempts=int(row["attempts"]),
        next_attempt_at=row["next_attempt_at"],
        claimed_by=row["claimed_by"],
        lease_until=row["lease_until"],
        last_error=row["last_error"],
        failed_phase=row["failed_phase"],
        created_at=row["created_at"],
        applicable_at=row["applicable_at"],
        records_applied_at=row["records_applied_at"],
        failed_at=row["failed_at"],
        turn_id=row["turn_id"],
        landed_status=row["landed_status"],
    )


def _row_and_due(row: dict[str, Any] | None) -> tuple[OutboxRow, float | None] | None:
    """A fetched :data:`_ROW_AND_DUE` row, with the seconds until its next attempt: ``None`` when it is due."""
    return None if row is None else (outbox_row(row), None if row["due"] else row["retry_in"])


class _OutboxStore(_StoreBase):
    """The ``state_outbox`` statements."""

    # -- the states a row names ----------------------------------------------
    async def _hold_states(self, cur: Any, states: Sequence[str]) -> None:
        """Hold the declarations of ``states`` until the caller's transaction ends, so no delete of one passes its row.

        The first, in name order, that no declaration stands under raises
        :class:`~tai42_contract.ownership.HeldNameGoneError`.
        """
        if not states:
            return
        standing = await self._share_declarations(cur, states)
        for state in sorted(states):
            if state not in standing:
                raise gone_state(state)

    async def _outbox_take_state(self, cur: Any, state: str) -> None:
        """Take the part of ``state``, whose declaration the caller deletes, off every row that names it.

        Its name, its writes, its subjects and its record keys go. A row left naming no state goes too where it
        failed or its records are unapplied; one whose calls are still to run stays.
        """
        await cur.execute(
            sql.SQL(
                "SELECT {columns} FROM state_outbox WHERE states @> ARRAY[%s]::text[] ORDER BY id FOR UPDATE"
            ).format(columns=_COLUMNS),
            (state,),
        )
        rows = [outbox_row(row) for row in await cur.fetchall()]
        for row in rows:
            await cur.execute(
                "UPDATE state_outbox SET states = %s, records = %s, subjects = %s, record_keys = %s WHERE id = %s",
                (
                    [name for name in row.states if name != state],
                    Json([item.model_dump(mode="json") for item in row.records if item.written_state != state]),
                    Json([staged.model_dump(mode="json") for staged in row.subjects if staged.state != state]),
                    [key for key in row.record_keys if subject_of_record_key(key)[0] != state],
                    row.id,
                ),
            )
        if rows:
            await cur.execute(
                "DELETE FROM state_outbox WHERE id = ANY(%s) AND states = '{}' "
                "AND (status = 'failed' OR records_applied_at IS NULL)",
                ([row.id for row in rows],),
            )

    # -- enqueue -------------------------------------------------------------
    async def outbox_insert(
        self,
        *,
        record_keys: Sequence[str],
        subject_keys: Sequence[str],
        targets: Sequence[str],
        states: Sequence[str],
        run_id: str | None,
        trace_id: str | None,
        parent_span_id: str | None,
        records: Sequence[OutboxItem],
        subjects: Sequence[OutboxSubject],
        calls: Sequence[OutboxCall],
        turn_id: str | None,
        admit_persons_in_txn: PersonAdmission,
        conn: AsyncConnection[Any] | None = None,
    ) -> int:
        """Insert one row and return its id: in its own small transaction, or in the caller's ``conn``.

        Every state the row names is held (:meth:`_hold_states`), one that does not stand refusing the row.
        Every ``person`` subject the row stages (each staged subject, its canonical and its aliases)
        has its person gate taken shared and is passed to ``admit_persons_in_txn`` before the
        insert. A row with records starts ``pending``; a calls-only row starts in ``calls`` with its
        (empty) record part marked applied; either is applicable from its insert. ``turn_id`` is the
        turn the save was written in, so it orders after what that turn holds for its reply only once
        the reply lands.
        """
        status_sql = sql.SQL("'pending', NULL" if records else "'calls', clock_timestamp()")
        staged = [s for item in subjects for s in (item.subject, item.canonical, *item.aliases)]
        async with self._write_cursor(conn) as cur:
            await self._hold_states(cur, states)
            await admit_persons_in_txn(await lock_person_gates_shared(cur, staged))
            await cur.execute(
                sql.SQL(
                    "INSERT INTO state_outbox (status, records_applied_at, applicable_at, record_keys, subject_keys, "
                    "targets, states, run_id, trace_id, parent_span_id, records, subjects, calls, turn_id) "
                    "VALUES ({status}, clock_timestamp(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "RETURNING id"
                ).format(status=status_sql),
                (
                    list(record_keys),
                    list(subject_keys),
                    list(targets),
                    list(states),
                    run_id,
                    trace_id,
                    parent_span_id,
                    Json([item.model_dump(mode="json") for item in records]),
                    Json([item.model_dump(mode="json") for item in subjects]),
                    Json([call.model_dump(mode="json") for call in calls]),
                    turn_id,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                raise AssertionError("INSERT ... RETURNING returned no row")
            return int(row["id"])

    # -- the held outcome rows ----------------------------------------------
    async def outbox_insert_awaiting(
        self,
        conn: AsyncConnection[Any],
        *,
        turn_id: str,
        record_keys: Sequence[str],
        subject_keys: Sequence[str],
        targets: Sequence[str],
        states: Sequence[str],
        run_id: str | None,
        trace_id: str | None,
        parent_span_id: str | None,
        records: Sequence[OutboxItem],
        calls: Sequence[OutboxCall],
        admit_persons_in_txn: PersonAdmission,
    ) -> int:
        """Insert one row awaiting ``turn_id``'s reply outcome on the caller's ``conn``; its id.

        Every state the row names is held (:meth:`_hold_states`), one that does not stand refusing the row.
        Every ``person`` subject a held write names has its person gate taken shared and is passed to
        ``admit_persons_in_txn`` before the insert.
        """
        held = [item.write.subject for item in records if item.write is not None]
        async with conn.cursor(row_factory=dict_row) as cur:
            await self._hold_states(cur, states)
            await admit_persons_in_txn(await lock_person_gates_shared(cur, held))
            await cur.execute(
                "INSERT INTO state_outbox (status, turn_id, record_keys, subject_keys, targets, states, run_id, "
                "trace_id, parent_span_id, records, subjects, calls) "
                "VALUES ('awaiting_outcome', %s, %s, %s, %s, %s, %s, %s, %s, %s, '[]', %s) RETURNING id",
                (
                    turn_id,
                    list(record_keys),
                    list(subject_keys),
                    list(targets),
                    list(states),
                    run_id,
                    trace_id,
                    parent_span_id,
                    Json([item.model_dump(mode="json") for item in records]),
                    Json([call.model_dump(mode="json") for call in calls]),
                ),
            )
            row = await cur.fetchone()
            if row is None:
                raise AssertionError("INSERT ... RETURNING returned no row")
            return int(row["id"])

    async def outbox_lock_held(self, conn: AsyncConnection[Any], turn_id: str) -> list[OutboxRow]:
        """Every row held for ``turn_id``'s reply, awaiting or parked, locked on the caller's transaction."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT {columns} FROM state_outbox WHERE turn_id = %s AND {held} ORDER BY id FOR UPDATE"
                ).format(columns=_COLUMNS, held=_HELD),
                (turn_id,),
            )
            return [outbox_row(r) for r in await cur.fetchall()]

    async def outbox_mark_released(
        self,
        conn: AsyncConnection[Any],
        row_id: int,
        *,
        landed_status: str,
        records: Sequence[OutboxItem],
        calls: Sequence[OutboxCall],
    ) -> None:
        """On the caller's transaction: release a held row with its completed writes and calls.

        A row with writes turns ``pending``; a calls-only row turns ``calls`` with its (empty) record
        part marked applied. Either becomes applicable now, so its ``applicable_at`` is set.
        """
        status_sql = sql.SQL("'pending'" if records else "'calls', records_applied_at = clock_timestamp()")
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET status = {status}, applicable_at = clock_timestamp(), "
                    "landed_status = %s, records = %s, calls = %s WHERE id = %s AND {held}"
                ).format(status=status_sql, held=_HELD),
                (
                    landed_status,
                    Json([item.model_dump(mode="json") for item in records]),
                    Json([call.model_dump(mode="json") for call in calls]),
                    row_id,
                ),
            )

    async def outbox_finish_unmade(self, turn_id: str) -> int:
        """Delete every row held for ``turn_id``'s reply, awaiting or parked, applying none; the number deleted."""
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL("DELETE FROM state_outbox WHERE turn_id = %s AND {held}").format(held=_HELD), (turn_id,)
            )
            return cur.rowcount

    async def outbox_park(self, turn_id: str) -> int:
        """Park every row awaiting ``turn_id``'s reply, which comes from a later execution; the number parked."""
        async with self._write_cursor(None) as cur:
            await cur.execute(
                "UPDATE state_outbox SET status = 'parked' WHERE turn_id = %s AND status = 'awaiting_outcome'",
                (turn_id,),
            )
            return cur.rowcount

    async def outbox_rekey(self, from_turn: str, to_turn: str, subject_keys: Sequence[str]) -> int:
        """Move every row held for ``from_turn``'s reply to ``to_turn``, parked, its keys widened by ``subject_keys``.

        The number moved.
        """
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET turn_id = %s, status = 'parked', "
                    "subject_keys = ARRAY(SELECT DISTINCT k FROM unnest(subject_keys || %s::text[]) AS k) "
                    "WHERE turn_id = %s AND {held}"
                ).format(held=_HELD),
                (to_turn, list(subject_keys), from_turn),
            )
            return cur.rowcount

    async def outbox_take_parked(self, conn: AsyncConnection[Any], turn_id: str) -> list[OutboxRow]:
        """On the caller's transaction: delete every row parked on ``turn_id`` and return them, oldest first."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                sql.SQL("DELETE FROM state_outbox WHERE turn_id = %s AND status = 'parked' RETURNING {columns}").format(
                    columns=_COLUMNS
                ),
                (turn_id,),
            )
            return sorted((outbox_row(r) for r in await cur.fetchall()), key=lambda row: row.id)

    # -- single-row reads ----------------------------------------------------
    async def outbox_row(self, row_id: int) -> OutboxRow | None:
        """The row ``row_id`` as it stands, or ``None`` when it is gone."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_outbox WHERE id = %s").format(columns=_COLUMNS), (row_id,)
            )
            row = await cur.fetchone()
            return None if row is None else outbox_row(row)

    async def outbox_status(self, row_id: int) -> tuple[str, str | None] | None:
        """``(status, claimed_by)`` of row ``row_id``, or ``None`` when it is gone — one primary-key read."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT status, claimed_by FROM state_outbox WHERE id = %s", (row_id,))
            row = await cur.fetchone()
            return None if row is None else (row["status"], row["claimed_by"])

    async def outbox_record_keys(self, row_id: int) -> list[str] | None:
        """The record keys of row ``row_id`` (read without a lock), or ``None`` when it is gone."""
        async with self._read_cursor(None) as cur:
            await cur.execute("SELECT record_keys FROM state_outbox WHERE id = %s", (row_id,))
            row = await cur.fetchone()
            return None if row is None else list(row["record_keys"])

    # -- the record apply's transaction --------------------------------------
    async def outbox_lock_keys(self, conn: AsyncConnection[Any], keys: Sequence[str], timeout_seconds: float) -> None:
        """Bound every lock wait of the transaction, then take each key's advisory lock in sorted order."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT set_config('lock_timeout', %s, true)", (f"{max(1, int(timeout_seconds * 1000))}ms",)
            )
            for key in sorted(set(keys)):
                await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    async def outbox_older_unapplied(
        self, conn: AsyncConnection[Any], row_id: int, keys: Sequence[str]
    ) -> tuple[int, str] | None:
        """The oldest row older than ``row_id`` with unapplied records on any of ``keys``: ``(id, status)``.

        A row held in flight for ``row_id``'s own turn is not one: the turn's own writes apply before it.
        """
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT id, status FROM state_outbox WHERE id < %s AND record_keys && %s::text[] "
                    "AND {unapplied} ORDER BY id LIMIT 1"
                ).format(unapplied=_unapplied_for("(SELECT turn_id FROM state_outbox WHERE id = %s)")),
                (row_id, list(keys), row_id),
            )
            row = await cur.fetchone()
            return None if row is None else (int(row["id"]), row["status"])

    async def outbox_lock_row(self, conn: AsyncConnection[Any], row_id: int) -> tuple[OutboxRow, float | None] | None:
        """Row ``row_id`` locked ``FOR UPDATE`` on the caller's transaction, or ``None`` when it is gone.

        Beside it, the seconds until its next attempt is due: ``None`` when it is due.
        """
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(_ROW_AND_DUE + sql.SQL(" FOR UPDATE"), (row_id,))
            return _row_and_due(await cur.fetchone())

    async def outbox_finish_records(self, conn: AsyncConnection[Any], row_id: int, *, has_calls: bool) -> None:
        """On the apply's transaction: delete the row, or move it to its calls phase."""
        async with conn.cursor(row_factory=dict_row) as cur:
            if has_calls:
                await cur.execute(
                    "UPDATE state_outbox SET status = 'calls', records_applied_at = clock_timestamp(), attempts = 0, "
                    "next_attempt_at = NULL, last_error = NULL WHERE id = %s",
                    (row_id,),
                )
            else:
                await cur.execute("DELETE FROM state_outbox WHERE id = %s", (row_id,))

    async def outbox_record_failure(
        self,
        row_id: int,
        *,
        phase: str,
        error: str,
        retryable: bool,
        max_attempts: int,
        retry_base_seconds: float,
        retry_cap_seconds: float,
        claim: str | None,
    ) -> tuple[str, int, float | None] | None:
        """Record one failed attempt; a ``retryable`` one below ``max_attempts`` backs off, any other fails the row.

        The records phase expects the row ``pending`` and due, so a failure met in its backoff
        records nothing, and counts the attempt here; the calls phase
        expects it ``running`` under ``claim`` (whose claim already counted the attempt), and a retry
        returns it to ``calls`` with the claim released. Returns the row's status, its attempts and
        the seconds until its next attempt (``None`` for a failed row) after, or ``None`` when the row
        is not in the expected state.
        """
        retry_status = "pending" if phase == "records" else "calls"
        expect = (
            sql.SQL("status = 'pending' AND {due}").format(due=_DUE)
            if phase == "records"
            else sql.SQL("status = 'running' AND claimed_by = %(claim)s")
        )
        retry = sql.SQL("%(retryable)s AND attempts + %(inc)s < %(max)s")
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET attempts = attempts + %(inc)s, last_error = %(error)s, "
                    "status = CASE WHEN {retry} THEN %(retry)s ELSE 'failed' END, "
                    "next_attempt_at = CASE WHEN {retry} THEN clock_timestamp() "
                    "+ make_interval(secs => LEAST(%(cap)s, %(base)s * power(2, attempts + %(inc)s - 1))) END, "
                    "failed_phase = CASE WHEN {retry} THEN NULL ELSE %(phase)s END, "
                    "failed_at = CASE WHEN {retry} THEN NULL ELSE clock_timestamp() END, "
                    "claimed_by = NULL, lease_until = NULL "
                    "WHERE id = %(id)s AND {expect} RETURNING status, attempts, {retry_in}"
                ).format(retry=retry, expect=expect, retry_in=_RETRY_IN),
                {
                    "inc": 1 if phase == "records" else 0,
                    "error": error,
                    "retryable": retryable,
                    "max": max_attempts,
                    "retry": retry_status,
                    "cap": retry_cap_seconds,
                    "base": retry_base_seconds,
                    "phase": phase,
                    "id": row_id,
                    "claim": claim,
                },
            )
            row = await cur.fetchone()
            return None if row is None else (row["status"], int(row["attempts"]), row["retry_in"])

    async def outbox_row_and_due(self, row_id: int) -> tuple[OutboxRow, float | None] | None:
        """:meth:`outbox_lock_row`'s answer, read without a lock."""
        async with self._read_cursor(None) as cur:
            await cur.execute(_ROW_AND_DUE, (row_id,))
            return _row_and_due(await cur.fetchone())

    async def outbox_fail(self, row_id: int, *, phase: str, error: str, claim: str | None) -> bool:
        """Fail row ``row_id`` outright (``running`` under ``claim``); ``False`` when the claim no longer holds.

        The claim ran no call, so it is not counted among the row's attempts.
        """
        async with self._write_cursor(None) as cur:
            await cur.execute(
                "UPDATE state_outbox SET status = 'failed', failed_phase = %s, failed_at = clock_timestamp(), "
                "attempts = attempts - 1, last_error = %s, claimed_by = NULL, lease_until = NULL "
                "WHERE id = %s AND status = 'running' AND claimed_by = %s",
                (phase, error, row_id, claim),
            )
            return bool(cur.rowcount)

    # -- the calls claim -----------------------------------------------------
    async def outbox_claim_calls(self, row_id: int, claim: str, lease_seconds: float) -> tuple[str, OutboxRow] | None:
        """Claim row ``row_id``'s calls: ``(previous status, row)``, or ``None`` when another holds them.

        A row in ``calls`` (due), or ``running`` whose lease lapsed, is claimed when no OLDER
        outstanding row shares one of its subject keys, a row held in flight for the claimed row's own
        turn aside. The row is locked and its status read first, in the claim's transaction, so the
        previous status is the one the claim replaces.
        """
        async with self._write_cursor(None) as cur:
            await cur.execute("SELECT status FROM state_outbox WHERE id = %s FOR UPDATE", (row_id,))
            locked = await cur.fetchone()
            if locked is None:
                return None
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET status = 'running', claimed_by = %(claim)s, "
                    "lease_until = {lease_end}, attempts = attempts + 1 "
                    "WHERE id = %(id)s AND ({claimable}) "
                    "AND NOT EXISTS (SELECT 1 FROM state_outbox o WHERE o.id < %(id)s "
                    "AND o.subject_keys && state_outbox.subject_keys "
                    "AND {outstanding}) "
                    "RETURNING {columns}"
                ).format(
                    lease_end=_lease_ahead("%(lease)s"),
                    claimable=_CALLS_CLAIMABLE,
                    outstanding=_outstanding_for("state_outbox.turn_id", alias="o."),
                    columns=_COLUMNS,
                ),
                {"id": row_id, "claim": claim, "lease": lease_seconds},
            )
            row = await cur.fetchone()
            return None if row is None else (locked["status"], outbox_row(row))

    async def outbox_heartbeat(self, row_id: int, claim: str, lease_seconds: float) -> bool:
        """Extend the claim's lease; ``False`` when the claim was taken over."""
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET lease_until = {lease_end} "
                    "WHERE id = %s AND status = 'running' AND claimed_by = %s"
                ).format(lease_end=_lease_ahead("%s")),
                (lease_seconds, row_id, claim),
            )
            return bool(cur.rowcount)

    async def outbox_call_done(self, row_id: int, claim: str) -> bool:
        """Count one call done under the claim; ``False`` when the claim was taken over.

        The attempts and the last error are the current call's: the claim goes on into the next one, whose
        first attempt it is.
        """
        async with self._write_cursor(None) as cur:
            await cur.execute(
                "UPDATE state_outbox SET calls_done = calls_done + 1, attempts = 1, last_error = NULL "
                "WHERE id = %s AND claimed_by = %s",
                (row_id, claim),
            )
            return bool(cur.rowcount)

    async def outbox_delete_claimed(self, row_id: int, claim: str) -> bool:
        """Delete the row after its last call; ``False`` when the claim was taken over."""
        async with self._write_cursor(None) as cur:
            await cur.execute("DELETE FROM state_outbox WHERE id = %s AND claimed_by = %s", (row_id, claim))
            return bool(cur.rowcount)

    # -- the drains ----------------------------------------------------------
    async def outbox_unapplied_on_records(self, keys: Sequence[str]) -> list[tuple[int, str]]:
        """``(id, status)`` of every row with unapplied records on any of ``keys``, in id order.

        Here and in every drain below, a row held in flight for the ambient turn is not listed.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT id, status FROM state_outbox WHERE record_keys && %s::text[] AND {unapplied} ORDER BY id"
                ).format(unapplied=_unapplied_for("%s::text")),
                (list(keys), _own_turn()),
            )
            return [(int(r["id"]), r["status"]) for r in await cur.fetchall()]

    async def outbox_unapplied_on_state(self, state: str) -> list[OutboxRow]:
        """Every row with unapplied records writing ``state``, in id order."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT {columns} FROM state_outbox WHERE states @> ARRAY[%s]::text[] AND {unapplied} ORDER BY id"
                ).format(columns=_COLUMNS, unapplied=_unapplied_for("%s::text")),
                (state, _own_turn()),
            )
            return [outbox_row(r) for r in await cur.fetchall()]

    async def outbox_outstanding_on_subjects(self, keys: Sequence[str]) -> list[tuple[int, str, list[str]]]:
        """``(id, status, subject_keys)`` of every outstanding row on any of ``keys``, in id order."""
        return await self._rows_on_subjects(keys, _outstanding_for("%s::text"))

    async def outbox_outstanding_or_parked_on_subjects(self, keys: Sequence[str]) -> list[tuple[int, str, list[str]]]:
        """``(id, status, subject_keys)`` of every outstanding or parked row on any of ``keys``, in id order."""
        return await self._rows_on_subjects(keys, _outstanding_or_parked_for("%s::text"))

    async def _rows_on_subjects(
        self, keys: Sequence[str], standing: sql.Composable
    ) -> list[tuple[int, str, list[str]]]:
        """``(id, status, subject_keys)`` of the rows on any of ``keys`` the filter ``standing`` leaves, in id order.

        ``standing`` has one placeholder, the ambient turn's.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT id, status, subject_keys FROM state_outbox WHERE subject_keys && %s::text[] "
                    "AND {standing} ORDER BY id"
                ).format(standing=standing),
                (list(keys), _own_turn()),
            )
            return [(int(r["id"]), r["status"], list(r["subject_keys"])) for r in await cur.fetchall()]

    async def outbox_outstanding_on_targets(
        self, targets: Sequence[str]
    ) -> list[tuple[int, str, list[str], list[str]]]:
        """``(id, status, subject_keys, targets)`` of each outstanding or parked row under one of ``targets``, by id."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT id, status, subject_keys, targets FROM state_outbox WHERE targets && %s::text[] "
                    "AND {outstanding_or_parked} ORDER BY id"
                ).format(outstanding_or_parked=_outstanding_or_parked_for("%s::text")),
                (list(targets), _own_turn()),
            )
            return [
                (int(r["id"]), r["status"], list(r["subject_keys"]), list(r["targets"])) for r in await cur.fetchall()
            ]

    async def outbox_calls_waiting_on(self, tools: Sequence[str]) -> list[tuple[int, str, str]]:
        """``(id, status, tool)`` per row with an unfinished deferred call of one of ``tools``, by id, then tool.

        A row in any status is listed, the ambient turn's own among them: its call still runs that tool.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT DISTINCT id, status, call ->> 'target' AS tool FROM state_outbox "
                "CROSS JOIN LATERAL json_array_elements(calls) WITH ORDINALITY AS deferred (call, place) "
                "WHERE place > calls_done AND call ->> 'kind' = 'tool' AND call ->> 'target' = ANY(%s::text[]) "
                "ORDER BY id, tool",
                (list(tools),),
            )
            return [(int(r["id"]), r["status"], r["tool"]) for r in await cur.fetchall()]

    async def outbox_blocker(self, row_id: int, subject_keys: Sequence[str]) -> tuple[int, str, list[str]] | None:
        """The oldest outstanding row older than ``row_id`` sharing a subject key: what its calls claim waits on.

        A row held in flight for ``row_id``'s own turn is not one, as in the claim.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT id, status, subject_keys FROM state_outbox WHERE id < %s AND subject_keys && %s::text[] "
                    "AND {outstanding} ORDER BY id LIMIT 1"
                ).format(outstanding=_outstanding_for("(SELECT turn_id FROM state_outbox WHERE id = %s)")),
                (row_id, list(subject_keys), row_id),
            )
            row = await cur.fetchone()
            return None if row is None else (int(row["id"]), row["status"], list(row["subject_keys"]))

    async def outbox_check_records(self, conn: AsyncConnection[Any], keys: Sequence[str]) -> bool:
        """Whether any row has unapplied records on ``keys`` — on the caller's transaction."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                sql.SQL("SELECT {pending} AS pending").format(
                    pending=_pending_save_on("%s::text[]", _unapplied_for("%s::text"))
                ),
                (list(keys), _own_turn()),
            )
            row = await cur.fetchone()
            return bool(row and row["pending"])

    async def outbox_unapplied_states(self) -> list[str]:
        """Every state some row with unapplied records writes."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT DISTINCT unnest(states) AS state FROM state_outbox WHERE {unapplied} ORDER BY state"
                ).format(unapplied=_unapplied_for("%s::text")),
                (_own_turn(),),
            )
            return [r["state"] for r in await cur.fetchall()]

    # -- the sweep -----------------------------------------------------------
    async def outbox_due_pending(self, limit: int) -> list[int]:
        """Ids of the ``pending`` rows due for an apply, oldest first."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT id FROM state_outbox WHERE status = 'pending' AND {due} ORDER BY id LIMIT %s").format(
                    due=_DUE
                ),
                (limit,),
            )
            return [int(r["id"]) for r in await cur.fetchall()]

    async def outbox_due_calls(self, limit: int) -> list[int]:
        """Ids of the rows whose calls are due or whose claim lapsed, oldest first."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT id FROM state_outbox WHERE {claimable} ORDER BY id LIMIT %s").format(
                    claimable=_CALLS_CLAIMABLE
                ),
                (limit,),
            )
            return [int(r["id"]) for r in await cur.fetchall()]

    async def outbox_status_counts(
        self, *, states: Collection[str] | None = None
    ) -> list[tuple[str, int, datetime | None]]:
        """``(status, rows, oldest applicable_at)`` per status; ``None`` for a status whose rows are all held.

        ``states`` counts only the rows writing some of them and no other state.
        """
        within, params = _within(states)
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "SELECT status, count(*) AS n, min(applicable_at) AS oldest FROM state_outbox "
                    "WHERE {within} GROUP BY status"
                ).format(within=within),
                params,
            )
            return [(r["status"], int(r["n"]), r["oldest"]) for r in await cur.fetchall()]

    # -- the operator doors --------------------------------------------------
    async def outbox_page(
        self,
        *,
        status: PendingSavesFilter | None,
        limit: int,
        before: int | None,
        states: Collection[str] | None = None,
    ) -> list[OutboxRow]:
        """Rows newest first by id, keyset before ``before``.

        ``status`` ``failed``, ``awaiting_outcome`` or ``parked`` keeps the rows in that status only;
        ``outstanding`` or ``None`` keeps every row, since every row in the outbox is a save not yet
        applied, the failed and held ones included. ``states`` keeps only the rows writing
        some of them and no other state.
        """
        within, params = _within(states)
        where: list[sql.Composable] = [within]
        if status is not None and status != "outstanding":
            where.append(sql.SQL("status = %s"))
            params.append(status)
        if before is not None:
            where.append(sql.SQL("id < %s"))
            params.append(before)
        params.append(limit)
        async with self._read_cursor(None) as cur:
            await cur.execute(
                sql.SQL("SELECT {columns} FROM state_outbox WHERE {where} ORDER BY id DESC LIMIT %s").format(
                    columns=_COLUMNS, where=sql.SQL(" AND ").join(where)
                ),
                tuple(params),
            )
            return [outbox_row(r) for r in await cur.fetchall()]

    async def outbox_requeue_failed(self, row_id: int) -> OutboxRow | None:
        """Requeue a ``failed`` row: back to ``pending`` (records unapplied) or ``calls``; ``None`` when not failed.

        The requeued row is applicable again from now, so its ``applicable_at`` is reset.
        """
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "UPDATE state_outbox SET status = "
                    "CASE WHEN records_applied_at IS NULL THEN 'pending' ELSE 'calls' END, "
                    "applicable_at = clock_timestamp(), attempts = 0, next_attempt_at = NULL, last_error = NULL, "
                    "failed_phase = NULL, failed_at = NULL "
                    "WHERE id = %s AND status = 'failed' RETURNING {columns}"
                ).format(columns=_COLUMNS),
                (row_id,),
            )
            row = await cur.fetchone()
            return None if row is None else outbox_row(row)

    async def outbox_discard(self, row_id: int) -> OutboxRow | None:
        """Delete a ``failed`` row, or one held for its turn's reply, and return it; ``None`` when neither."""
        async with self._write_cursor(None) as cur:
            await cur.execute(
                sql.SQL(
                    "DELETE FROM state_outbox WHERE id = %s AND (status = 'failed' OR {held}) RETURNING {columns}"
                ).format(held=_HELD, columns=_COLUMNS),
                (row_id,),
            )
            row = await cur.fetchone()
            return None if row is None else outbox_row(row)
