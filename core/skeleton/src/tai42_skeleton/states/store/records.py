"""Alias-aware ``state_records`` reads — subject resolution, single-record and view reads, and export reads."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence
from typing import Any, Final

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from tai42_contract.states.models import StateSubject

from tai42_skeleton.states.outbox.keys import record_key
from tai42_skeleton.states.outbox.models import OutboxPending
from tai42_skeleton.states.outbox.predicates import own_turn, pending_save_on, unapplied_for

from .base import _StoreBase

_STATE_RECORDS_SQL: Final = (
    "SELECT target_kind, target_name, subject_kind, subject_key, data FROM state_records "
    "WHERE state = %s ORDER BY target_kind, target_name, subject_kind, subject_key"
)


# Whether the record a read names has an unapplied pending save, by :func:`_pending_check_params`.
_OUTBOX_PENDING: Final = pending_save_on("%(keys)s::text[]", unapplied_for("%(turn)s::text"))


def _pending_check_params(state: str, subject: StateSubject) -> dict[str, Any]:
    """The named parameters of a read of ``subject`` that tells whether its record has an unapplied pending save."""
    return {
        "keys": [record_key(state, subject)],
        "turn": own_turn(),
        "state": state,
        "tk": subject.target_kind,
        "tn": subject.target_name,
        "kind": subject.kind,
        "key": subject.key,
    }


class _RecordReadStore(_StoreBase):
    """Alias-aware reads over ``state_records`` and ``state_subject_aliases``."""

    async def _resolve_subject(
        self, cur: Any, state: str, subject: StateSubject, *, check_outbox: bool
    ) -> tuple[str, str]:
        """The canonical ``(kind, key)`` for ``subject`` — one indexed lookup on the CALLER's cursor.

        Joins the caller's transaction (and its declaration-row lock, which serializes against every fold).
        No alias row ⇒ the subject IS its own canonical. Target scope never changes across a fold.
        ``check_outbox`` (a caller on its own pooled connection) folds the pending-save check into the
        same statement and raises :class:`OutboxPending` when the subject's record has an unapplied
        pending save not held for the ambient turn; a transaction-threaded caller passes ``False``.
        """
        if not check_outbox:
            await cur.execute(
                "SELECT canonical_kind, canonical_key FROM state_subject_aliases "
                "WHERE state = %s AND target_kind = %s AND target_name = %s AND alias_kind = %s AND alias_key = %s",
                (state, subject.target_kind, subject.target_name, subject.kind, subject.key),
            )
            row = await cur.fetchone()
            return (subject.kind, subject.key) if row is None else (row["canonical_kind"], row["canonical_key"])
        await cur.execute(
            sql.SQL(
                "SELECT a.canonical_kind, a.canonical_key, {pending} AS outbox_pending "
                "FROM (SELECT 1) AS one LEFT JOIN state_subject_aliases a "
                "ON a.state = %(state)s AND a.target_kind = %(tk)s AND a.target_name = %(tn)s "
                "AND a.alias_kind = %(kind)s AND a.alias_key = %(key)s"
            ).format(pending=_OUTBOX_PENDING),
            _pending_check_params(state, subject),
        )
        row = await cur.fetchone()
        if row is None:
            raise AssertionError("the subject-resolve statement returns one row")
        if row["outbox_pending"]:
            raise OutboxPending([record_key(state, subject)])
        if row["canonical_kind"] is None:
            return subject.kind, subject.key
        return row["canonical_kind"], row["canonical_key"]

    @staticmethod
    async def _survivors_of(
        cur: Any, names: Sequence[tuple[str, StateSubject]]
    ) -> dict[tuple[str, StateSubject], StateSubject]:
        """The surviving subject of each ``(state, subject)`` in ``names`` that is merged into another, in one read."""
        await cur.execute(
            "SELECT n.place, a.canonical_kind, a.canonical_key FROM unnest(%s::text[], %s::text[], %s::text[], "
            "%s::text[], %s::text[]) WITH ORDINALITY "
            "AS n(state, target_kind, target_name, alias_kind, alias_key, place) "
            "JOIN state_subject_aliases a USING (state, target_kind, target_name, alias_kind, alias_key)",
            (
                [state for state, _subject in names],
                [subject.target_kind for _state, subject in names],
                [subject.target_name for _state, subject in names],
                [subject.kind for _state, subject in names],
                [subject.key for _state, subject in names],
            ),
        )
        survivors: dict[tuple[str, StateSubject], StateSubject] = {}
        for row in await cur.fetchall():
            state, subject = names[row["place"] - 1]
            survivors[(state, subject)] = StateSubject(
                target_kind=subject.target_kind,
                target_name=subject.target_name,
                kind=row["canonical_kind"],
                key=row["canonical_key"],
            )
        return survivors

    async def read_record_view(
        self, state: str, subject: StateSubject, *, conn: AsyncConnection[Any] | None = None
    ) -> dict[str, Any]:
        """The read door's view: ``{data, seq, canonical_subject, folded_from}``.

        ``data`` and ``seq`` are ``None`` when there is no record; the canonical the subject resolves to and
        ``folded_from`` (every alias of it) are answered either way. ONE statement reads the alias, the
        record and the aliases, so a fold or an erase that commits meanwhile is seen whole or not at all.
        With ``conn`` the read joins the caller's transaction (an attach reconciler reading its own
        in-flight merges). A read on its own pooled connection raises :class:`OutboxPending` when the
        subject has an unapplied pending save.
        """
        pending = (
            sql.SQL(", {pending} AS outbox_pending ").format(pending=_OUTBOX_PENDING) if conn is None else sql.SQL(" ")
        )
        async with self._read_cursor(conn) as cur:
            await cur.execute(
                sql.SQL(
                    "WITH canonical AS (SELECT COALESCE(a.canonical_kind, %(kind)s) AS kind, "
                    "COALESCE(a.canonical_key, %(key)s) AS key FROM (SELECT 1) AS one "
                    "LEFT JOIN state_subject_aliases a ON a.state = %(state)s "
                    "AND a.target_kind = %(tk)s AND a.target_name = %(tn)s "
                    "AND a.alias_kind = %(kind)s AND a.alias_key = %(key)s) "
                    "SELECT c.kind, c.key, r.data, extract(epoch FROM r.updated_at)::float8 AS seq, "
                    "COALESCE((SELECT json_agg(json_build_array(f.alias_kind, f.alias_key) "
                    "ORDER BY f.alias_kind, f.alias_key) FROM state_subject_aliases f "
                    "WHERE f.state = %(state)s AND f.target_kind = %(tk)s AND f.target_name = %(tn)s "
                    "AND f.canonical_kind = c.kind AND f.canonical_key = c.key), '[]'::json) AS folded_from"
                    "{pending}FROM canonical c LEFT JOIN state_records r "
                    "ON r.state = %(state)s AND r.target_kind = %(tk)s AND r.target_name = %(tn)s "
                    "AND r.subject_kind = c.kind AND r.subject_key = c.key"
                ).format(pending=pending),
                _pending_check_params(state, subject),
            )
            row = await cur.fetchone()
        if row is None:
            raise AssertionError("the record-view statement returns one row")
        if row.get("outbox_pending"):
            raise OutboxPending([record_key(state, subject)])

        def named(kind: str, key: str) -> StateSubject:
            return StateSubject(target_kind=subject.target_kind, target_name=subject.target_name, kind=kind, key=key)

        return {
            "data": row["data"],
            "seq": row["seq"],
            "canonical_subject": named(row["kind"], row["key"]),
            "folded_from": [named(kind, key) for kind, key in row["folded_from"]],
        }

    async def subjects_cleared_with(self, subject: StateSubject) -> list[StateSubject]:
        """``subject`` and every subject whose record or alias :meth:`clear_subject` erases with it, by kind and key.

        Under each state: the canonical ``subject`` is folded into, and every alias of the canonical
        it resolves to (itself where it is no alias).
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT canonical_kind AS kind, canonical_key AS key FROM state_subject_aliases "
                "WHERE target_kind = %(tk)s AND target_name = %(tn)s AND alias_kind = %(kind)s AND alias_key = %(key)s "
                "UNION SELECT a.alias_kind, a.alias_key FROM state_subject_aliases a "
                "WHERE a.target_kind = %(tk)s AND a.target_name = %(tn)s "
                "AND ((a.canonical_kind = %(kind)s AND a.canonical_key = %(key)s) "
                "OR EXISTS (SELECT 1 FROM state_subject_aliases b WHERE b.state = a.state "
                "AND b.target_kind = a.target_kind AND b.target_name = a.target_name "
                "AND b.alias_kind = %(kind)s AND b.alias_key = %(key)s "
                "AND b.canonical_kind = a.canonical_kind AND b.canonical_key = a.canonical_key))",
                {"tk": subject.target_kind, "tn": subject.target_name, "kind": subject.kind, "key": subject.key},
            )
            named = {(subject.kind, subject.key)} | {(r["kind"], r["key"]) for r in await cur.fetchall()}
        return [
            StateSubject(target_kind=subject.target_kind, target_name=subject.target_name, kind=kind, key=key)
            for kind, key in sorted(named)
        ]

    async def export_records(self, state: str) -> list[dict[str, Any]]:
        """Every record of a state as export rows ``{target_kind, target_name, subject_kind, subject_key, data}``.

        The backup exporter's read.
        """
        async with self._read_cursor(None) as cur:
            await cur.execute(_STATE_RECORDS_SQL, (state,))
            return list(await cur.fetchall())

    @staticmethod
    async def stream_state_records(conn: AsyncConnection[Any], state: str) -> AsyncGenerator[dict[str, Any]]:
        """Every record of ``state`` in subject order, streamed through a server-side cursor on ``conn``'s transaction.

        Rows are ``{target_kind, target_name, subject_kind, subject_key, data}``.
        """
        async with conn.cursor(name="state_records_stream", row_factory=dict_row) as cur:
            await cur.execute(_STATE_RECORDS_SQL, (state,))
            async for row in cur:
                yield row

    async def list_aliases(self, state: str) -> list[dict[str, Any]]:
        """Every subject-alias row of a state — the backup exporter's read."""
        async with self._read_cursor(None) as cur:
            await cur.execute(
                "SELECT target_kind, target_name, alias_kind, alias_key, canonical_kind, canonical_key, mode "
                "FROM state_subject_aliases WHERE state = %s "
                "ORDER BY target_kind, target_name, alias_kind, alias_key",
                (state,),
            )
            return list(await cur.fetchall())
