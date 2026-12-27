"""Keyset-paged subject/record listing, containment search, and the write-ledger query."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from tai42_contract.states.models import StateSubject
from tai42_kit.clients.impl.postgres import read_connection

from .base import _StoreBase
from .connection import _pool, _settings
from .cursors import _split_cursor


class _RecordQueryStore(_StoreBase):
    """Keyset-paged subject/record listing + the write-ledger query."""

    async def list_subjects(
        self, state: str, *, kind: str | None, limit: int, cursor: str | None, conn: AsyncConnection[Any] | None = None
    ) -> list[dict[str, Any]]:
        """One keyset page of a state's subjects, ordered by the FULL subject identity.

        Ordered by ``(target_kind, target_name, subject_kind, subject_key)`` (optionally
        one ``kind``), each row ``{target_kind, target_name, kind, key, updated_at}``,
        starting strictly after ``cursor`` (the packed identity of the last row seen). With
        ``conn`` the read joins the caller's transaction.
        """
        after = ("", "", "", "") if cursor is None else _split_cursor(cursor)
        async with self._read_cursor(conn) as cur:
            if kind is None:
                await cur.execute(
                    "SELECT target_kind, target_name, subject_kind, subject_key, "
                    "extract(epoch FROM updated_at)::float8 AS updated_at FROM state_records "
                    "WHERE state = %s AND (target_kind, target_name, subject_kind, subject_key) > (%s, %s, %s, %s) "
                    "ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s",
                    (state, *after, limit),
                )
            else:
                await cur.execute(
                    "SELECT target_kind, target_name, subject_kind, subject_key, "
                    "extract(epoch FROM updated_at)::float8 AS updated_at FROM state_records "
                    "WHERE state = %s AND (target_kind, target_name, subject_kind, subject_key) > (%s, %s, %s, %s) "
                    "AND subject_kind = %s ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s",
                    (state, *after, kind, limit),
                )
            return list(await cur.fetchall())

    async def list_records(
        self, state: str, *, kind: str | None, limit: int, cursor: str | None, conn: AsyncConnection[Any] | None = None
    ) -> list[dict[str, Any]]:
        """One keyset page of a state's records — :meth:`list_subjects` plus each row's ``data`` document.

        Ordered and cursored identically to :meth:`list_subjects` (the subjects page stays doc-free;
        this is the read a schema check pages over), each row
        ``{target_kind, target_name, subject_kind, subject_key, data, updated_at}``.
        """
        after = ("", "", "", "") if cursor is None else _split_cursor(cursor)
        async with self._read_cursor(conn) as cur:
            if kind is None:
                await cur.execute(
                    "SELECT target_kind, target_name, subject_kind, subject_key, data, "
                    "extract(epoch FROM updated_at)::float8 AS updated_at FROM state_records "
                    "WHERE state = %s AND (target_kind, target_name, subject_kind, subject_key) > (%s, %s, %s, %s) "
                    "ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s",
                    (state, *after, limit),
                )
            else:
                await cur.execute(
                    "SELECT target_kind, target_name, subject_kind, subject_key, data, "
                    "extract(epoch FROM updated_at)::float8 AS updated_at FROM state_records "
                    "WHERE state = %s AND (target_kind, target_name, subject_kind, subject_key) > (%s, %s, %s, %s) "
                    "AND subject_kind = %s ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s",
                    (state, *after, kind, limit),
                )
            return list(await cur.fetchall())

    async def search_records(
        self, state: str, containment: dict[str, Any], *, limit: int, cursor: str | None
    ) -> list[dict[str, Any]]:
        """One keyset page of the subjects whose record data CONTAINS ``containment``.

        Served by ``data::jsonb @> containment`` over the GIN ``jsonb_path_ops`` index, ordered
        and cursored over the FULL subject identity ``(target_kind, target_name,
        subject_kind, subject_key)``.
        """
        after = ("", "", "", "") if cursor is None else _split_cursor(cursor)
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            await cur.execute(
                "SELECT target_kind, target_name, subject_kind, subject_key, "
                "extract(epoch FROM updated_at)::float8 AS updated_at FROM state_records "
                "WHERE state = %s AND (target_kind, target_name, subject_kind, subject_key) > (%s, %s, %s, %s) "
                "AND data::jsonb @> %s::jsonb ORDER BY target_kind, target_name, subject_kind, subject_key LIMIT %s",
                (state, *after, Jsonb(containment), limit),
            )
            return list(await cur.fetchall())

    async def writes(
        self, state: str, subject: StateSubject, *, limit: int, before: int | None
    ) -> list[dict[str, Any]]:
        """One keyset page of a subject's write ledger, newest first (by ``id`` DESC).

        Starts strictly before ``before`` (the last ``id`` seen). The page spans the writes under every
        name of the record: the canonical the subject resolves to and each alias of it, so the writes
        made before a fold stay in the trail.
        """
        async with (
            _pool(_settings()) as pool,
            read_connection(pool) as conn,
            conn.cursor(row_factory=dict_row) as cur,
        ):
            kind, key = await self._resolve_subject(cur, state, subject, check_outbox=True)
            older = "" if before is None else "AND id < %(before)s "
            await cur.execute(
                "WITH names AS (SELECT %(kind)s::text AS subject_kind, %(key)s::text AS subject_key "  # noqa: S608 a constant clause, no input
                "UNION SELECT alias_kind, alias_key FROM state_subject_aliases "
                "WHERE state = %(state)s AND target_kind = %(tk)s AND target_name = %(tn)s "
                "AND canonical_kind = %(kind)s AND canonical_key = %(key)s) "
                "SELECT w.id, w.seq, w.at, w.door, w.actor, w.consumer, w.meta, w.run_id, w.turn_id, w.inbound_id, "
                "w.paths, w.op_id FROM names CROSS JOIN LATERAL (SELECT * FROM state_writes "
                "WHERE state = %(state)s AND target_kind = %(tk)s AND target_name = %(tn)s "
                "AND subject_kind = names.subject_kind AND subject_key = names.subject_key "
                f"{older}ORDER BY id DESC LIMIT %(limit)s) AS w ORDER BY w.id DESC LIMIT %(limit)s",
                {
                    "state": state,
                    "tk": subject.target_kind,
                    "tn": subject.target_name,
                    "kind": kind,
                    "key": key,
                    "before": before,
                    "limit": limit,
                },
            )
            return list(await cur.fetchall())
