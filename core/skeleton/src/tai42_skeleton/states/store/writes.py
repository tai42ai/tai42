"""The record write path — replace, path-op apply, RTBF erase and subject fold.

Each records the ``state_writes`` provenance row and the ``state_applied_ops``
idempotency ledger.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import AsyncConnection
from psycopg.errors import LockNotAvailable
from psycopg.rows import dict_row
from psycopg.types.json import Json, Jsonb
from tai42_contract.errors import UnavailableError
from tai42_contract.states.errors import StateNotFoundError, SubjectFoldError
from tai42_contract.states.models import CompletedOrigin, StateSubject
from tai42_kit.states.apply import apply_ops as apply_path_ops
from tai42_kit.states.apply import partition_guarded
from tai42_kit.states.record_validation import validate_document

from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.predicates import UNAPPLIED

from .base import ApplyEntry, ApplyEntrySource, _StoreBase
from .connection import _pool, _settings
from .cursors import _subject_cols
from .person_gate import lock_person_gates_shared, person_gate_key
from .trace import _refuse_composing_shape, stamp_trace, trace_stamp


@dataclass(frozen=True, slots=True)
class ProjectedWrite:
    """One staged write's commit bookkeeping on a compare-and-set subject write.

    ``ledger`` inserts ``op_id`` into the idempotency ledger; ``row`` records one ``state_writes``
    row with ``paths`` and the completed ``origin``.
    """

    op_id: str | None
    paths: list[list[Any]]
    origin: CompletedOrigin
    ledger: bool
    row: bool


# Admits a written subject inside its transaction from the locked declaration's ``subject_kinds``
# and the canonical subject the write lands on (the subject itself when it has no alias).
SubjectAdmission = Callable[[list[str], StateSubject], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class DerivedOps:
    """The ops of a program, derived from the document the write holds locked.

    ``version`` is the declaration version the program was resolved at; ``derive`` takes the record's
    document (``None`` = no record) and gives its ops.
    """

    version: int
    derive: Callable[[dict[str, Any] | None], Awaitable[list[dict[str, Any]]]]


class DeclarationMovedError(Exception):
    """The declaration is no longer at the version a write's program was resolved at; nothing was written."""


# The ledger columns of a key that belongs to no record.
_NO_RECORD = ("", "", "", "", "")


class _ProjectionMovedError(Exception):
    """The compare-and-set found a moved base, a moved declaration version, or a ledger conflict."""


class _RecordWriteStore(_StoreBase):
    """The record write path plus the ``state_writes`` provenance row and ``state_applied_ops`` idempotency ledger."""

    async def _resolve_admitted(
        self,
        cur: Any,
        state: str,
        subject: StateSubject,
        subject_kinds: list[str],
        admit: SubjectAdmission,
        *,
        check_outbox: bool,
        also_gated: Sequence[StateSubject] = (),
    ) -> StateSubject:
        """Resolve ``subject`` to the canonical its write lands on, gate both, admit both; the canonical.

        Runs under the declaration lock ``FOR SHARE``, which ``erase_subject`` and ``clear_subject``
        also take while they delete a canonical's aliases, so the alias read here can be followed by
        that delete in the same window. The admission of the resolved person covers it: the person
        gates of ``subject``, its canonical and ``also_gated`` are taken shared in one key-ordered
        acquisition, then ``admit`` runs with the canonical, so a write through an alias onto a
        ``person`` record is ordered against that person's erase and admitted like a direct one.
        """
        kind, key = await self._resolve_subject(cur, state, subject, check_outbox=check_outbox)
        canonical = StateSubject(target_kind=subject.target_kind, target_name=subject.target_name, kind=kind, key=key)
        await lock_person_gates_shared(cur, [*also_gated, subject, canonical])
        await admit(subject_kinds, canonical)
        return canonical

    @staticmethod
    async def _insert_write(
        cur: Any,
        state: str,
        tk: str,
        tn: str,
        kind: str,
        key: str,
        seq: float | None,
        origin: CompletedOrigin,
        paths: list[list[Any]],
        op_id: str | None,
    ) -> None:
        """Record one ``state_writes`` row in the caller's transaction.

        The row carries the completed origin plus the touched paths.
        """
        await cur.execute(
            "INSERT INTO state_writes "
            "(state, target_kind, target_name, subject_kind, subject_key, seq, at, door, actor, consumer, meta, "
            "run_id, turn_id, inbound_id, paths, op_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                state,
                tk,
                tn,
                kind,
                key,
                seq,
                origin.door,
                origin.actor,
                origin.consumer,
                Jsonb(origin.meta) if origin.meta is not None else None,
                origin.run_id,
                origin.turn_id,
                origin.inbound_id,
                Jsonb(paths),
                op_id,
            ),
        )

    async def replace(
        self,
        state: str,
        subject: StateSubject,
        data: dict[str, Any],
        *,
        origin: CompletedOrigin,
        catalog: ApplyEntrySource,
        validate_subject_in_txn: SubjectAdmission,
        validate: bool = True,
        conn: AsyncConnection[Any] | None = None,
        check_outbox: bool = True,
    ) -> tuple[dict[str, Any], float]:
        """Replace ``subject``'s whole document with ``data`` and record the write.

        ONE txn under the declaration ``FOR SHARE`` lock, which reads the ``version`` and the
        declared ``subject_kinds``. The subject resolves through the alias table first; the person
        gates of the subject and its canonical are taken shared and ``validate_subject_in_txn``
        refuses the subject (with its canonical) under those locks, so the write is admitted by the
        declaration it lands under and ordered against the erase of the person it writes. ``data``
        is validated whole with the declaration version's validator (``validate=False`` leaves the
        check to a caller that validates the batch it belongs to); the write records paths ``[[]]``
        (the whole document). With ``conn`` the write joins the
        caller's transaction (the unit of work's commit replaying a staged replace alongside the
        batch's other writes). Without ``conn`` the write raises :class:`OutboxPending`, before
        writing, when the subject has an unapplied pending save (unless ``check_outbox`` is off).
        """
        async with self._write_cursor(conn) as cur:
            version, subject_kinds = await self._lock_declaration(cur, state, "SHARE")
            canonical = await self._resolve_admitted(
                cur, state, subject, subject_kinds, validate_subject_in_txn, check_outbox=check_outbox and conn is None
            )
            kind, key = canonical.kind, canonical.key
            entry = await catalog.write_entry(cur, state, version)
            if validate:
                validate_document(entry.validator, data)
            await cur.execute(
                "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data, "
                "updated_at) VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp()) "
                "ON CONFLICT (state, target_kind, target_name, subject_kind, subject_key) DO UPDATE SET "
                "data = EXCLUDED.data, updated_at = clock_timestamp() "
                "RETURNING extract(epoch FROM updated_at)::float8 AS seq",
                (state, subject.target_kind, subject.target_name, kind, key, Json(data)),
            )
            seq_row = await cur.fetchone()
            seq = None if seq_row is None else seq_row["seq"]
            await self._insert_write(
                cur, state, subject.target_kind, subject.target_name, kind, key, seq, origin, [[]], None
            )
            return data, float(seq or 0.0)

    @staticmethod
    async def _lock_declaration(cur: Any, state: str, mode: Literal["SHARE", "UPDATE"]) -> tuple[int, list[str]]:
        """Lock the declaration row (``SHARE`` or ``UPDATE``) and read ``(version, subject_kinds)``.

        An undeclared state raises loudly.
        """
        if mode == "SHARE":
            await cur.execute(
                "SELECT version, subject_kinds FROM state_declarations WHERE name = %s FOR SHARE", (state,)
            )
        else:
            await cur.execute(
                "SELECT version, subject_kinds FROM state_declarations WHERE name = %s FOR UPDATE", (state,)
            )
        decl = await cur.fetchone()
        if decl is None:
            raise StateNotFoundError(f"no state declared as {state!r}")
        return int(decl["version"]), list(decl["subject_kinds"])

    async def read_apply_context(
        self, state: str, *, catalog: ApplyEntrySource, conn: AsyncConnection[Any] | None = None
    ) -> tuple[int, list[str], ApplyEntry]:
        """The inputs :meth:`apply_ops` validates and projects with, read WITHOUT holding a lock across a scope.

        Returns ``(version, subject_kinds, entry)`` — the declaration version, its declared subject
        kinds, and the entry (validator, composed regime paths, traced attach prefixes) built at that
        version — read under a ``FOR SHARE`` lock held only for this read, so an in-scope unit of
        work projects a staged write against the identical inputs a commit at the same version
        applies it under. An undeclared state raises loudly.
        """
        async with self._write_cursor(conn) as cur:
            version, subject_kinds = await self._lock_declaration(cur, state, "SHARE")
            entry = await catalog.write_entry(cur, state, version)
            return version, subject_kinds, entry

    async def op_applied(self, state: str, canonical: StateSubject, op_id: str) -> bool:
        """Whether ``op_id`` is in the idempotency ledger for the record of ``canonical`` — what a staged replay checks.

        A staged write carrying an ``op_id`` a prior commit already recorded projects as
        ``applied=False`` (no re-write), matching what :meth:`apply_ops` answers at commit.
        """
        return await self._in_ledger((state, *_subject_cols(canonical)), op_id)

    async def write_set_recorded(self, set_key: str) -> bool:
        """Whether the write set ``set_key`` names is in the ledger."""
        return await self._in_ledger(_NO_RECORD, set_key)

    async def _in_ledger(self, record: tuple[str, str, str, str, str], op_id: str) -> bool:
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT 1 AS present FROM state_applied_ops WHERE state = %s AND target_kind = %s "
                "AND target_name = %s AND subject_kind = %s AND subject_key = %s AND op_id = %s",
                (*record, op_id),
            )
            return await cur.fetchone() is not None

    async def record_write_set(self, set_key: str, *, conn: AsyncConnection[Any]) -> bool:
        """Record the write set ``set_key`` names in the ledger on ``conn``; ``False`` where it is recorded already.

        Where another transaction is recording the same key, this waits for that one to end.
        """
        async with conn.cursor(row_factory=dict_row) as cur:
            return await self._insert_ledger(cur, _NO_RECORD, [set_key])

    async def surviving_subjects(
        self, names: Sequence[tuple[str, StateSubject]], *, conn: AsyncConnection[Any]
    ) -> dict[tuple[str, StateSubject], StateSubject]:
        """The surviving subject of each ``(state, subject)`` in ``names``, itself where it is merged into none.

        Every named declaration is locked ``FOR SHARE`` on ``conn``, in name order, so no fold moves a
        survivor before ``conn`` ends.
        """
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT name FROM state_declarations WHERE name = ANY(%s) ORDER BY name FOR SHARE",
                (sorted({state for state, _subject in names}),),
            )
            merged = await self._survivors_of(cur, names)
        return {name: merged.get(name, name[1]) for name in names}

    async def apply_ops(
        self,
        state: str,
        subject: StateSubject,
        ops: list[dict[str, Any]] | DerivedOps,
        *,
        op_id: str | None,
        origin: CompletedOrigin,
        catalog: ApplyEntrySource,
        validate_subject_in_txn: SubjectAdmission,
        validate: bool = True,
        conn: AsyncConnection[Any] | None = None,
        check_outbox: bool = True,
    ) -> tuple[bool, dict[str, Any] | None, float | None, list[dict[str, Any]]]:
        """Apply a batch of path-addressed ops to one record, in ONE txn.

        Returns ``(applied, merged_document, seq, guarded_skipped)`` —
        ``(False, None, None, [])`` on an op-id replay, and where a program derives no op.

        Order (pinned): the declaration row ``FOR SHARE`` — the schema-change serialization pin, reading the
        ``version`` and the declared ``subject_kinds``; a program resolved at another version raises
        :class:`DeclarationMovedError`; the subject resolve through the alias table; the
        person gates, shared, of the subject and its canonical; ``validate_subject_in_txn`` refuses the
        subject (with its canonical) under those locks; the version's entry (validator,
        composed regime + traced paths) from ``catalog`` (a miss reads the effective schema and the
        attachments on this transaction); refuse a ``composing`` shape violation of given ops BEFORE any
        write; the ATOMIC UPSERT-LOCK on the record row; the op-ledger ``INSERT ... ON CONFLICT DO NOTHING``
        under the canonical when ``op_id`` is set (replay ⇒ return without touching the record or running a
        program); a program's ops, derived from the LOCKED document and refused as given ones are; the
        COMPARE-AND-SET GUARD filter; the ``_trace`` stamp under a traced attach; the SHARED pure ops apply;
        the whole-document validation (skipped with ``validate=False``, for a caller that validates the batch
        the write belongs to); the UPDATE + ``state_writes`` row as ONE writable CTE. With ``conn`` the write
        joins the caller's transaction (a reconciler's record write commits or rolls back with the attach);
        without it the subject resolve raises :class:`OutboxPending`, before any write, when the subject has an
        unapplied pending save (unless ``check_outbox`` is off).
        """
        async with self._write_cursor(conn) as cur:
            version, subject_kinds = await self._lock_declaration(cur, state, "SHARE")
            if isinstance(ops, DerivedOps) and ops.version != version:
                raise DeclarationMovedError

            # Refuse the subject inside this transaction, under the declaration lock and the
            # person-subject gates: the one locked read of the declaration serves the subject
            # admission check AND the entry the validation uses; the door does not separately
            # pre-read the declaration.
            canonical = await self._resolve_admitted(
                cur, state, subject, subject_kinds, validate_subject_in_txn, check_outbox=check_outbox and conn is None
            )
            kind, key = canonical.kind, canonical.key
            where = (state, subject.target_kind, subject.target_name, kind, key)

            entry = await catalog.write_entry(cur, state, version)
            regime_paths, traced_paths = entry.regime_paths, entry.traced_paths

            if not isinstance(ops, DerivedOps):
                _refuse_composing_shape(ops, regime_paths)

            await cur.execute(
                "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data, "
                "updated_at) VALUES (%s, %s, %s, %s, %s, '{}', clock_timestamp()) "
                "ON CONFLICT (state, target_kind, target_name, subject_kind, subject_key) DO UPDATE SET "
                "state = EXCLUDED.state "
                "RETURNING data, extract(epoch FROM updated_at)::float8 AS seq, (xmax = 0) AS inserted",
                where,
            )
            record = await cur.fetchone()
            if record is None:
                raise AssertionError
            current = record["data"]

            batch = await self._ops_for_locked(cur, where, record, ops, op_id, regime_paths)
            if not batch:
                if record["inserted"]:
                    await self._delete_record(cur, where)
                return (False, None, None, [])

            applied_ops, guarded_skipped = partition_guarded(current, batch)

            if not applied_ops:
                if record["inserted"]:
                    await self._delete_record(cur, where)
                    return (True, None, None, guarded_skipped)
                return (True, current, record["seq"], guarded_skipped)

            # Stamp ``_trace`` under a traced attach, before the apply + validation.
            if traced_paths:
                applied_ops = stamp_trace(applied_ops, traced_paths, trace_stamp(origin))

            merged = apply_path_ops(current, applied_ops)
            if validate:
                validate_document(entry.validator, merged)

            # The record UPDATE and its ``state_writes`` provenance row (touched paths =
            # each applied op's absolute path) land in ONE writable CTE: the UPDATE's returned
            # ``seq`` feeds the write row and comes back to the caller, so the two statements are
            # one round-trip.
            paths = [list(op.get("path") or []) for op in applied_ops]
            await cur.execute(
                "WITH upd AS ("
                "UPDATE state_records SET data = %s, updated_at = clock_timestamp() "
                "WHERE state = %s AND target_kind = %s AND target_name = %s "
                "AND subject_kind = %s AND subject_key = %s "
                "RETURNING extract(epoch FROM updated_at)::float8 AS seq"
                "), w AS ("
                "INSERT INTO state_writes "
                "(state, target_kind, target_name, subject_kind, subject_key, seq, at, door, actor, consumer, "
                "meta, run_id, turn_id, inbound_id, paths, op_id) "
                "SELECT %s, %s, %s, %s, %s, (SELECT seq FROM upd), now(), %s, %s, %s, %s, %s, %s, %s, %s, %s"
                ") SELECT seq FROM upd",
                (
                    Json(merged),
                    *where,
                    *where,
                    origin.door,
                    origin.actor,
                    origin.consumer,
                    Jsonb(origin.meta) if origin.meta is not None else None,
                    origin.run_id,
                    origin.turn_id,
                    origin.inbound_id,
                    Jsonb(paths),
                    op_id,
                ),
            )
            seq_row = await cur.fetchone()
            seq = None if seq_row is None else seq_row["seq"]
            return (True, merged, seq, guarded_skipped)

    async def _ops_for_locked(
        self,
        cur: Any,
        where: tuple[str, str, str, str, str],
        record: dict[str, Any],
        ops: list[dict[str, Any]] | DerivedOps,
        op_id: str | None,
        regime_paths: list[tuple[list[Any], str, str]],
    ) -> list[dict[str, Any]]:
        """The ops to apply to the locked ``record``; none on an op-id replay and where a program derives none.

        The replay check is the ledger insert, which runs before the program does; an op-id whose program
        derives nothing leaves the ledger again.
        """
        if op_id is not None and not await self._insert_ledger(cur, where, [op_id]):
            return []
        if not isinstance(ops, DerivedOps):
            return ops
        derived = await ops.derive(None if record["inserted"] else record["data"])
        if not derived and op_id is not None:
            await cur.execute(
                "DELETE FROM state_applied_ops WHERE state = %s AND target_kind = %s AND target_name = %s "
                "AND subject_kind = %s AND subject_key = %s AND op_id = %s",
                (*where, op_id),
            )
        _refuse_composing_shape(derived, regime_paths)
        return derived

    async def write_projected(
        self,
        state: str,
        subject: StateSubject,
        *,
        version: int,
        base_seq: float | None,
        document: dict[str, Any] | None,
        writes: Sequence[ProjectedWrite],
        conn: AsyncConnection[Any],
    ) -> tuple[bool, float | None]:
        """Write a subject's already-validated projected ``document`` if nothing moved since it was staged.

        Inside a SAVEPOINT on the caller's transaction: the declaration row ``FOR SHARE`` must
        still be at ``version``; the record (alias-resolved, locked through the upsert-lock) must
        still be at ``base_seq`` (``None`` = absent); every ledger ``op_id`` must insert fresh.
        Then the document lands (or, with no ``document``, a placeholder the lock created is
        removed) with one ``state_writes`` row per written item, all sharing the record's one new
        ``seq``. Returns ``(True, seq)``; on any mismatch the savepoint rolls back and the answer
        is ``(False, None)`` — the caller replays. No validation runs here: the document was
        validated when it was staged under ``version``.
        """
        try:
            async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                return True, await self._write_projected_on(cur, state, subject, version, base_seq, document, writes)
        except _ProjectionMovedError:
            return False, None

    async def _write_projected_on(
        self,
        cur: Any,
        state: str,
        subject: StateSubject,
        version: int,
        base_seq: float | None,
        document: dict[str, Any] | None,
        writes: Sequence[ProjectedWrite],
    ) -> float | None:
        """The compare-and-set write on the savepoint's cursor; raises :class:`_ProjectionMovedError` on a mismatch."""
        current_version, _kinds = await self._lock_declaration(cur, state, "SHARE")
        kind, key = await self._resolve_subject(cur, state, subject, check_outbox=False)
        where = (state, subject.target_kind, subject.target_name, kind, key)
        await cur.execute(
            "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data, "
            "updated_at) VALUES (%s, %s, %s, %s, %s, '{}', clock_timestamp()) "
            "ON CONFLICT (state, target_kind, target_name, subject_kind, subject_key) DO UPDATE SET "
            "state = EXCLUDED.state "
            "RETURNING data, extract(epoch FROM updated_at)::float8 AS seq, (xmax = 0) AS inserted",
            where,
        )
        record = await cur.fetchone()
        if record is None:
            raise AssertionError
        current_seq = None if record["inserted"] else record["seq"]
        fresh = current_version == version and current_seq == base_seq
        if not fresh or not await self._insert_ledger(cur, where, [w.op_id for w in writes if w.ledger]):
            raise _ProjectionMovedError
        if document is None:
            if record["inserted"]:
                await self._delete_record(cur, where)
            return None
        await cur.execute(
            "UPDATE state_records SET data = %s, updated_at = clock_timestamp() "
            "WHERE state = %s AND target_kind = %s AND target_name = %s "
            "AND subject_kind = %s AND subject_key = %s "
            "RETURNING extract(epoch FROM updated_at)::float8 AS seq",
            (Json(document), *where),
        )
        seq_row = await cur.fetchone()
        seq = None if seq_row is None else float(seq_row["seq"])
        for write in writes:
            if write.row:
                await self._insert_write(
                    cur,
                    state,
                    subject.target_kind,
                    subject.target_name,
                    kind,
                    key,
                    seq,
                    write.origin,
                    write.paths,
                    write.op_id,
                )
        return seq

    @staticmethod
    async def _insert_ledger(cur: Any, record: tuple[str, str, str, str, str], op_ids: list[str | None]) -> bool:
        """Insert each ``op_id`` into the ledger for ``record``; ``False`` when any is already there."""
        for op_id in op_ids:
            await cur.execute(
                "INSERT INTO state_applied_ops (state, target_kind, target_name, subject_kind, subject_key, op_id, "
                "applied_at) VALUES (%s, %s, %s, %s, %s, %s, now()) ON CONFLICT DO NOTHING",
                (*record, op_id),
            )
            if cur.rowcount == 0:
                return False
        return True

    @staticmethod
    async def _delete_record(cur: Any, record: tuple[str, str, str, str, str]) -> int:
        """Delete the record row; the number deleted."""
        await cur.execute(
            "DELETE FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
            "AND subject_kind = %s AND subject_key = %s",
            record,
        )
        return cur.rowcount

    async def locked_entry(self, state: str, *, catalog: ApplyEntrySource, conn: AsyncConnection[Any]) -> ApplyEntry:
        """The entry at the declaration version read ``FOR SHARE`` on the caller's transaction."""
        async with conn.cursor(row_factory=dict_row) as cur:
            version, _kinds = await self._lock_declaration(cur, state, "SHARE")
            return await catalog.write_entry(cur, state, version)

    async def erase_subject(self, state: str, subject: StateSubject, *, origin: CompletedOrigin) -> None:
        """The RTBF delete — idempotent, ALIAS-AWARE, and audited.

        The key resolves to its canonical, the surviving record dies with every
        alias pointing at it, and the erase is recorded (paths ``[[]]``). ONE txn
        under the declaration ``FOR SHARE`` lock; an undeclared state falls through
        to a plain delete.
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute("SELECT name FROM state_declarations WHERE name = %s FOR SHARE", (state,))
            declared = await cur.fetchone() is not None
            if not declared:
                await cur.execute(
                    "DELETE FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
                    "AND subject_kind = %s AND subject_key = %s",
                    (state, *_subject_cols(subject)),
                )
                return
            kind, key = await self._resolve_subject(cur, state, subject, check_outbox=True)
            await cur.execute(
                "DELETE FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
                "AND subject_kind = %s AND subject_key = %s",
                (state, subject.target_kind, subject.target_name, kind, key),
            )
            deleted = cur.rowcount
            await cur.execute(
                "DELETE FROM state_subject_aliases WHERE state = %s AND target_kind = %s AND target_name = %s "
                "AND canonical_kind = %s AND canonical_key = %s",
                (state, subject.target_kind, subject.target_name, kind, key),
            )
            if deleted:
                await self._insert_write(
                    cur, state, subject.target_kind, subject.target_name, kind, key, None, origin, [[]], None
                )

    async def settle_person_writes(self, subject: StateSubject, *, timeout_seconds: float) -> None:
        """Take ``subject``'s person gate EXCLUSIVE in a transaction of its own, and commit.

        Returns once every transaction that took the gate shared before it has committed; a wait
        past ``timeout_seconds`` raises :class:`UnavailableError`, retriable, with nothing changed.
        """
        try:
            async with self._write_cursor(None) as cur:
                await cur.execute(
                    "SELECT set_config('lock_timeout', %s, true)", (f"{max(1, int(timeout_seconds * 1000))}ms",)
                )
                await cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (person_gate_key(subject),))
        except LockNotAvailable as exc:
            raise UnavailableError(
                f"person {subject.key!r}: a state write on it did not finish within {timeout_seconds}s; retry the erase"
            ) from exc

    async def clear_subject(self, subject: StateSubject, *, origin: CompletedOrigin) -> int:
        """The cross-state RTBF delete — every state the subject appears in, in ONE txn.

        Like :meth:`erase_subject` but WITHOUT the ``state`` filter: a reset that forgets the
        subject wherever any declaration keeps its memory. Each state the subject holds a record
        in, or is an alias or the survivor of one in, is taken under its declaration ``FOR SHARE`` lock,
        and the surviving record dies with every alias pointing at it; the erase of a record of a
        declared state is recorded (paths ``[[]]``). Alias-aware and idempotent. Returns
        the count of records erased across every state.
        """
        tk, tn, kind, key = _subject_cols(subject)
        erased = 0
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT state FROM state_records "
                "WHERE target_kind = %s AND target_name = %s AND subject_kind = %s AND subject_key = %s "
                "UNION "
                "SELECT state FROM state_subject_aliases "
                "WHERE target_kind = %s AND target_name = %s AND alias_kind = %s AND alias_key = %s "
                "UNION "
                "SELECT state FROM state_subject_aliases "
                "WHERE target_kind = %s AND target_name = %s AND canonical_kind = %s AND canonical_key = %s",
                (tk, tn, kind, key) * 3,
            )
            states = [row["state"] for row in await cur.fetchall()]
            for state in states:
                await cur.execute("SELECT name FROM state_declarations WHERE name = %s FOR SHARE", (state,))
                declared = await cur.fetchone() is not None
                canonical_kind, canonical_key = await self._resolve_subject(cur, state, subject, check_outbox=declared)
                deleted = await self._delete_record(cur, (state, tk, tn, canonical_kind, canonical_key))
                await cur.execute(
                    "DELETE FROM state_subject_aliases WHERE state = %s AND target_kind = %s AND target_name = %s "
                    "AND canonical_kind = %s AND canonical_key = %s",
                    (state, tk, tn, canonical_kind, canonical_key),
                )
                if declared and deleted:
                    await self._insert_write(
                        cur, state, tk, tn, canonical_kind, canonical_key, None, origin, [[]], None
                    )
                erased += deleted
        return erased

    async def fold_subject(
        self,
        state: str,
        subject: StateSubject,
        into: StateSubject,
        mode: str,
        *,
        origin: CompletedOrigin,
        catalog: ApplyEntrySource,
        validate_subjects_in_txn: SubjectAdmission,
    ) -> dict[str, Any]:
        """Fold ``subject`` into ``into`` in ONE txn under the declaration row ``FOR UPDATE``.

        Every ``apply_ops``'s ``FOR SHARE`` blocks, so no write lands mid-fold. Both keys resolve
        first; both subjects are admitted inside the transaction (``validate_subjects_in_txn``, from
        the locked declaration's ``subject_kinds`` and the canonical ``into`` resolves to, whose
        record the fold writes) after the person gates of both and of that canonical are taken
        shared.
        ``switch`` drops the subject's record; ``merge`` folds it into the survivor (survivor wins). Refusals raise
        :class:`SubjectFoldError`; a retried fold is a quiet no-op. Records one
        write row for the survivor.
        """
        if subject.target_kind != into.target_kind or subject.target_name != into.target_name:
            raise SubjectFoldError(
                f"cannot fold across targets: {subject.target_kind}/{subject.target_name} into "
                f"{into.target_kind}/{into.target_name}"
            )
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            version, subject_kinds = await self._lock_declaration(cur, state, "UPDATE")
            canonical_into = await self._resolve_admitted(
                cur, state, into, subject_kinds, validate_subjects_in_txn, check_outbox=False, also_gated=[subject]
            )
            target_kind, target_key = canonical_into.kind, canonical_into.key
            entry = await catalog.write_entry(cur, state, version)

            tk, tn = subject.target_kind, subject.target_name
            await cur.execute(
                "SELECT canonical_kind, canonical_key FROM state_subject_aliases "
                "WHERE state = %s AND target_kind = %s AND target_name = %s AND alias_kind = %s AND alias_key = %s",
                (state, tk, tn, subject.kind, subject.key),
            )
            existing = await cur.fetchone()
            # The declaration ``FOR UPDATE`` blocks every apply; a pending save enqueued since the
            # caller drained both subjects would apply under keys this fold rewrites.
            await cur.execute(
                "SELECT EXISTS (SELECT 1 FROM state_outbox WHERE record_keys && %s::text[] "  # noqa: S608 constant status predicates, no input
                f"AND {UNAPPLIED}) AS pending",
                ([record_key(state, s) for s in (subject, into, canonical_into)],),
            )
            pending_row = await cur.fetchone()
            if pending_row is not None and pending_row["pending"]:
                raise SubjectFoldError(f"subject {subject.kind}/{subject.key} has a pending save; retry the fold")

            from_view = {"kind": subject.kind, "key": subject.key}
            into_view = {"kind": target_kind, "key": target_key}
            if existing is not None:
                if existing["canonical_kind"] == target_kind and existing["canonical_key"] == target_key:
                    return {"mode": mode, "from": from_view, "into": into_view, "already": True, "flattened": 0}
                raise SubjectFoldError(
                    f"subject {subject.kind}/{subject.key} of state {state!r} is already folded into "
                    f"{existing['canonical_kind']}/{existing['canonical_key']}; folding it into "
                    f"{target_kind}/{target_key} would fork its identity"
                )
            if target_kind == subject.kind and target_key == subject.key:
                raise SubjectFoldError(
                    f"cannot fold subject {subject.kind}/{subject.key} of state {state!r} into itself"
                )

            await cur.execute(
                "SELECT data FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
                "AND subject_kind = %s AND subject_key = %s",
                (state, tk, tn, subject.kind, subject.key),
            )
            src_row = await cur.fetchone()

            report: dict[str, Any] = {"mode": mode, "from": from_view, "into": into_view, "already": False}
            survivor_seq: float | None = None
            if mode == "merge" and src_row is not None:
                await cur.execute(
                    "SELECT data FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
                    "AND subject_kind = %s AND subject_key = %s",
                    (state, tk, tn, target_kind, target_key),
                )
                dst_row = await cur.fetchone()
                dst_data: dict[str, Any] = {} if dst_row is None else dst_row["data"]
                merged = {**src_row["data"], **dst_data}  # survivor wins; old fills absent members
                try:
                    validate_document(entry.validator, merged)
                except Exception as exc:
                    raise SubjectFoldError(
                        f"merging subject {subject.kind}/{subject.key} into {target_kind}/{target_key} would leave an "
                        f"invalid document: {exc}"
                    ) from exc
                report["merged_members"] = sorted(k for k in src_row["data"] if k not in dst_data)
                await cur.execute(
                    "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data, "
                    "updated_at) VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp()) "
                    "ON CONFLICT (state, target_kind, target_name, subject_kind, subject_key) DO UPDATE SET "
                    "data = EXCLUDED.data, updated_at = clock_timestamp() "
                    "RETURNING extract(epoch FROM updated_at)::float8 AS seq",
                    (state, tk, tn, target_kind, target_key, Json(merged)),
                )
                seq_row = await cur.fetchone()
                survivor_seq = None if seq_row is None else seq_row["seq"]
            elif mode == "merge":
                report["merged_members"] = []

            if src_row is not None:
                await cur.execute(
                    "DELETE FROM state_records WHERE state = %s AND target_kind = %s AND target_name = %s "
                    "AND subject_kind = %s AND subject_key = %s",
                    (state, tk, tn, subject.kind, subject.key),
                )
            await cur.execute(
                "INSERT INTO state_subject_aliases (state, target_kind, target_name, alias_kind, alias_key, "
                "canonical_kind, canonical_key, mode) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (state, tk, tn, subject.kind, subject.key, target_kind, target_key, mode),
            )
            await cur.execute(
                "UPDATE state_subject_aliases SET canonical_kind = %s, canonical_key = %s "
                "WHERE state = %s AND target_kind = %s AND target_name = %s AND canonical_kind = %s "
                "AND canonical_key = %s",
                (target_kind, target_key, state, tk, tn, subject.kind, subject.key),
            )
            report["flattened"] = cur.rowcount
            # The op-ids already applied to the folded subject stay applied on the survivor.
            await cur.execute(
                "INSERT INTO state_applied_ops (state, target_kind, target_name, subject_kind, subject_key, op_id, "
                "applied_at) SELECT state, target_kind, target_name, %s, %s, op_id, applied_at FROM state_applied_ops "
                "WHERE state = %s AND target_kind = %s AND target_name = %s AND subject_kind = %s "
                "AND subject_key = %s ON CONFLICT DO NOTHING",
                (target_kind, target_key, state, tk, tn, subject.kind, subject.key),
            )
            await self._insert_write(cur, state, tk, tn, target_kind, target_key, survivor_seq, origin, [[]], None)
            return report
