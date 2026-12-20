"""The backup section's write-through record and subject-alias restore paths."""

from __future__ import annotations

from typing import Any, LiteralString

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tai42_contract.states.errors import StateNotFoundError
from tai42_contract.states.models import PERSON_KIND, CompletedOrigin, StateSubject
from tai42_kit.states.record_validation import validate_document

from .base import ApplyEntrySource, _StoreBase
from .connection import _pool, _settings
from .person_gate import PersonAdmission, lock_person_gates_shared

_RECORD_INSERT: LiteralString = (
    "INSERT INTO state_records (state, target_kind, target_name, subject_kind, subject_key, data, updated_at) "
    "VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp()) "
    "ON CONFLICT (state, target_kind, target_name, subject_kind, subject_key) "
)
_RECORD_SEQ: LiteralString = "RETURNING extract(epoch FROM updated_at)::float8 AS seq"
# A stored record is replaced, or left untouched with no row returned.
_RECORD_RESTORE_REPLACING: LiteralString = (
    _RECORD_INSERT + "DO UPDATE SET data = EXCLUDED.data, updated_at = clock_timestamp() " + _RECORD_SEQ
)
_RECORD_RESTORE_KEEPING: LiteralString = _RECORD_INSERT + "DO NOTHING " + _RECORD_SEQ

_ALIAS_INSERT: LiteralString = (
    "INSERT INTO state_subject_aliases (state, target_kind, target_name, alias_kind, alias_key, "
    "canonical_kind, canonical_key, mode) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (state, target_kind, target_name, alias_kind, alias_key) "
)
# A stored alias is replaced, or left untouched with a zero row count.
_ALIAS_RESTORE_REPLACING: LiteralString = (
    _ALIAS_INSERT + "DO UPDATE SET canonical_kind = EXCLUDED.canonical_kind, "
    "canonical_key = EXCLUDED.canonical_key, mode = EXCLUDED.mode"
)
_ALIAS_RESTORE_KEEPING: LiteralString = _ALIAS_INSERT + "DO NOTHING"


def _row_subject(row: dict[str, Any]) -> StateSubject:
    """The subject a record row restores."""
    return StateSubject(
        target_kind=row["target_kind"], target_name=row["target_name"], kind=row["subject_kind"], key=row["subject_key"]
    )


class _RestoreStore(_StoreBase):
    """The backup section's write-through restore paths for records and subject aliases."""

    async def restore_records(
        self,
        state: str,
        rows: list[dict[str, Any]],
        *,
        origin: CompletedOrigin,
        catalog: ApplyEntrySource,
        admit_persons_in_txn: PersonAdmission,
        overwrite: bool,
    ) -> int:
        """Restore record rows for ``state`` under the completed origin, validating each row written, in ONE txn.

        The backup section's own record-restore path. Each row carries its four subject columns
        plus ``data``. Every ``person`` subject of the rows has its person gate taken shared and is
        admitted by ``admit_persons_in_txn`` before any row is written. A record already stored is
        replaced under ``overwrite`` and left untouched otherwise; a row left untouched is not
        validated. A row written whose document the schema refuses rolls the whole restore back.
        Records one write per row written; returns the number of rows left untouched.
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT version, subject_kinds FROM state_declarations WHERE name = %s FOR SHARE", (state,)
            )
            decl = await cur.fetchone()
            if decl is None:
                raise StateNotFoundError(f"no state declared as {state!r}")
            entry = await catalog.write_entry(cur, state, int(decl["version"]))
            await admit_persons_in_txn(await lock_person_gates_shared(cur, (_row_subject(row) for row in rows)))
            statement = _RECORD_RESTORE_REPLACING if overwrite else _RECORD_RESTORE_KEEPING
            skipped = 0
            for row in rows:
                data = row["data"]
                tk, tn = row["target_kind"], row["target_name"]
                kind, key = row["subject_kind"], row["subject_key"]
                await cur.execute(statement, (state, tk, tn, kind, key, Jsonb(data)))
                seq_row = await cur.fetchone()
                if seq_row is None:
                    skipped += 1
                    continue
                # The insert's conflict check decides which rows are written; a refusal here
                # rolls the whole transaction back.
                validate_document(entry.validator, data)
                await self._insert_write(cur, state, tk, tn, kind, key, seq_row["seq"], origin, [[]], None)
        return skipped

    async def restore_aliases(
        self, state: str, rows: list[dict[str, Any]], *, admit_persons_in_txn: PersonAdmission, overwrite: bool
    ) -> int:
        """Restore subject-alias rows for ``state`` verbatim, in ONE txn (identity, not a write — no ledger row).

        Each row carries the target, the alias ``(kind, key)``, the canonical ``(kind, key)``
        and the ``mode``. Every ``person`` subject a row names, as its alias or its canonical, has
        its person gate taken shared and is passed to ``admit_persons_in_txn`` before any row is
        written. An alias already stored is replaced under ``overwrite`` and left untouched
        otherwise; returns the number of rows left untouched.
        """
        named = [
            StateSubject(target_kind=row["target_kind"], target_name=row["target_name"], kind=kind, key=key)
            for row in rows
            for kind, key in ((row["alias_kind"], row["alias_key"]), (row["canonical_kind"], row["canonical_key"]))
            if kind == PERSON_KIND
        ]
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            await admit_persons_in_txn(await lock_person_gates_shared(cur, named))
            statement = _ALIAS_RESTORE_REPLACING if overwrite else _ALIAS_RESTORE_KEEPING
            skipped = 0
            for row in rows:
                await cur.execute(
                    statement,
                    (
                        state,
                        row["target_kind"],
                        row["target_name"],
                        row["alias_kind"],
                        row["alias_key"],
                        row["canonical_kind"],
                        row["canonical_key"],
                        row["mode"],
                    ),
                )
                if cur.rowcount == 0:
                    skipped += 1
        return skipped
