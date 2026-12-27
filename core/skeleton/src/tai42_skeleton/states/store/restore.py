"""The backup section's write-through record and subject-alias restore paths."""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass, replace
from typing import Any, LiteralString

from psycopg.rows import dict_row
from psycopg.types.json import Json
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

_LINKS_RESTORE: LiteralString = (
    "INSERT INTO state_subject_aliases (state, target_kind, target_name, alias_kind, alias_key, "
    "canonical_kind, canonical_key, mode) SELECT %s, n.* FROM unnest(%s::text[], %s::text[], %s::text[], "
    "%s::text[], %s::text[], %s::text[], %s::text[]) AS n "
    "ON CONFLICT (state, target_kind, target_name, alias_kind, alias_key) "
    "DO UPDATE SET canonical_kind = EXCLUDED.canonical_kind, "
    "canonical_key = EXCLUDED.canonical_key, mode = EXCLUDED.mode"
)

# A subject within one state: its target kind and name, its kind and its key.
_Name = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class RestoreOutcome:
    """What a restore did not write: ``skipped`` rows already stored, and one line per row ``refused`` alone."""

    skipped: int
    refused: list[str]


@dataclass(frozen=True, slots=True)
class _Link:
    """One merge: the subject it points at, and the mode it was made in."""

    survivor: _Name
    mode: str


def _shown(name: _Name) -> str:
    return "/".join(name)


def _survivor(links: Mapping[_Name, _Link], name: _Name) -> _Name:
    """The subject ``name`` ends at through ``links``; a circle of links ends where it closes."""
    seen: set[_Name] = set()
    while name in links and name not in seen:
        seen.add(name)
        name = links[name].survivor
    return name


def _planned_links(
    stored: Mapping[_Name, _Link], rows: Sequence[tuple[_Name, _Link]], own_record: Set[_Name], *, overwrite: bool
) -> tuple[dict[_Name, _Link], RestoreOutcome]:
    """The links to write for ``rows`` over the ``stored`` ones, and the rows left out.

    Every link ends one hop from its survivor, a stored one the restore would leave two hops away
    included. A row is refused alone where its merged subject is in ``own_record``, which the link would
    hide, or where the link would point the subject at itself.
    """
    links = dict(stored)
    skipped = 0
    refused: list[str] = []
    for merged, link in rows:
        if merged in links and not overwrite:
            skipped += 1
            continue
        named = f"merge of subject {_shown(merged)} into {_shown(link.survivor)}"
        if merged in own_record:
            refused.append(f"{named}: the merged subject has a record of its own, which the merge would hide")
            continue
        links.pop(merged, None)
        survivor = _survivor(links, link.survivor)
        if survivor == merged:
            refused.append(f"{named}: the merge would point the subject at itself")
            if merged in stored:
                links[merged] = stored[merged]
            continue
        links[merged] = replace(link, survivor=survivor)
    flat = {merged: replace(link, survivor=_survivor(links, link.survivor)) for merged, link in links.items()}
    return {m: link for m, link in flat.items() if stored.get(m) != link}, RestoreOutcome(skipped, refused)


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
    ) -> RestoreOutcome:
        """Restore record rows for ``state`` under the completed origin, validating each row written, in ONE txn.

        The backup section's own record-restore path. Each row carries its four subject columns
        plus ``data``. A row whose subject is merged into another is refused alone: its record would be
        unreachable. Every ``person`` subject of the rows has its person gate taken shared and is
        admitted by ``admit_persons_in_txn`` before any row is written. A record already stored is
        replaced under ``overwrite`` and left untouched otherwise; a row left untouched is not
        validated. A row written whose document the schema refuses rolls the whole restore back.
        Records one write per row written.
        """
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            version, _kinds = await self._lock_declaration(cur, state, "SHARE")
            entry = await catalog.write_entry(cur, state, version)
            await admit_persons_in_txn(await lock_person_gates_shared(cur, (_row_subject(row) for row in rows)))
            statement = _RECORD_RESTORE_REPLACING if overwrite else _RECORD_RESTORE_KEEPING
            survivors = await self._survivors_of(cur, [(state, _row_subject(row)) for row in rows])
            skipped = 0
            refused: list[str] = []
            for row in rows:
                data = row["data"]
                tk, tn = row["target_kind"], row["target_name"]
                kind, key = row["subject_kind"], row["subject_key"]
                survivor = survivors.get((state, _row_subject(row)))
                if survivor is not None:
                    refused.append(
                        f"record of subject {_shown((tk, tn, kind, key))}: the subject is merged into "
                        f"{survivor.kind}/{survivor.key}"
                    )
                    continue
                await cur.execute(statement, (state, tk, tn, kind, key, Json(data)))
                seq_row = await cur.fetchone()
                if seq_row is None:
                    skipped += 1
                    continue
                # The insert's conflict check decides which rows are written; a refusal here
                # rolls the whole transaction back.
                validate_document(entry.validator, data)
                await self._insert_write(cur, state, tk, tn, kind, key, seq_row["seq"], origin, [[]], None)
        return RestoreOutcome(skipped, refused)

    async def restore_aliases(
        self, state: str, rows: list[dict[str, Any]], *, admit_persons_in_txn: PersonAdmission, overwrite: bool
    ) -> RestoreOutcome:
        """Restore the merge links of ``state``, in ONE txn (identity, not a write — no ledger row).

        Each row carries the target, the alias ``(kind, key)``, the canonical ``(kind, key)`` and the
        ``mode``. The declaration row is taken ``FOR UPDATE``, as a fold takes it, so no write resolves a
        subject while its links move. An alias already stored is replaced under ``overwrite`` and skipped
        otherwise; every link is stored pointing at its survivor (:func:`_planned_links`, which also says
        what is refused). Every ``person`` subject a row names, and every survivor written, has its person
        gate taken shared and is passed to ``admit_persons_in_txn`` before any link is written.
        """
        links = [
            (
                (row["target_kind"], row["target_name"], row["alias_kind"], row["alias_key"]),
                _Link(
                    (row["target_kind"], row["target_name"], row["canonical_kind"], row["canonical_key"]), row["mode"]
                ),
            )
            for row in rows
        ]
        async with (
            _pool(_settings()) as pool,
            pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await self._lock_declaration(cur, state, "UPDATE")
            await cur.execute(
                "SELECT target_kind, target_name, alias_kind, alias_key, canonical_kind, canonical_key, mode "
                "FROM state_subject_aliases WHERE state = %s",
                (state,),
            )
            stored = {
                (r["target_kind"], r["target_name"], r["alias_kind"], r["alias_key"]): _Link(
                    (r["target_kind"], r["target_name"], r["canonical_kind"], r["canonical_key"]), r["mode"]
                )
                for r in await cur.fetchall()
            }
            await cur.execute(
                "SELECT target_kind, target_name, subject_kind, subject_key FROM unnest(%s::text[], %s::text[], "
                "%s::text[], %s::text[]) AS n(target_kind, target_name, subject_kind, subject_key) "
                "JOIN state_records r USING (target_kind, target_name, subject_kind, subject_key) WHERE r.state = %s",
                (*([merged[part] for merged, _link in links] for part in range(4)), state),
            )
            own_record = {
                (r["target_kind"], r["target_name"], r["subject_kind"], r["subject_key"]) for r in await cur.fetchall()
            }
            written, outcome = _planned_links(stored, links, own_record, overwrite=overwrite)
            named = {name for merged, link in (*links, *written.items()) for name in (merged, link.survivor)}
            persons = [
                StateSubject.model_validate({"target_kind": tk, "target_name": tn, "kind": kind, "key": key})
                for tk, tn, kind, key in sorted(named)
                if kind == PERSON_KIND
            ]
            await admit_persons_in_txn(await lock_person_gates_shared(cur, persons))
            if written:
                columns = [(*merged, *link.survivor[2:], link.mode) for merged, link in written.items()]
                await cur.execute(_LINKS_RESTORE, (state, *(list(column) for column in zip(*columns, strict=True))))
        return outcome
