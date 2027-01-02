"""Postgres-backed store for the runs index (the ``run_index`` table and its ``run_calls``).

Mirrors the versioned-document store's transport idiom: Postgres is reached through
the app-pooled ``PostgresClient`` bound to the skeleton component, so it shares one
pool per DSN with the other durable stores and is closed centrally at shutdown. It is
a flat, append-then-terminally-update log — no versioning, no cache — since a run row
is written once at dispatch start (a session turn's in its session's write) and updated once at completion; a
session turn's row also takes its open work's calls and usage before and after that. A
run's nested calls are rows of their own, one per entry.

The list query carries the reader's scope and uses the STATIC optional-filter idiom
``(%s IS NULL OR col = %s)`` for every filter, so the SQL text is invariant regardless of
which filters are set and a caller never assembles SQL per request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from psycopg import sql
from tai42_contract.monitoring import TokenUsage
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.runs.models import (
    RunIndexCursor,
    RunIndexFilter,
    RunIndexPage,
    RunKind,
    RunOutcome,
    RunRow,
    RunScope,
    ScopedRunRow,
)
from tai42_skeleton.runs.nested_calls import entry_json

_COLUMNS = sql.SQL(
    "run_id, kind, door, principal, key, tool_name, preset_name, preset_version, trace_id, session_id, turn, "
    "interaction_id, outcome, error, started_at, ended_at, cost_usd, input_tokens, output_tokens, attempts, "
    "connections, resumed_interactions, order_key"
)

# Whether the reader reads a row whole: every row, the rows whose ``key`` a restricted reader is, or
# the rows whose ``principal`` an unrestricted reader is. ``COALESCE`` reads a NULL comparison (no
# principal on either side) as false.
_WHOLE = sql.SQL(
    "COALESCE(%(every)s::boolean OR (%(key)s::text IS NOT NULL AND key = %(key)s) "
    "OR (%(key)s::text IS NULL AND principal = %(principal)s::text), false)"
)

# The list statement under the reader's scope: the rows it reads whole, and, for an unrestricted
# reader, the rows of the presets it reads. Each filter on a field only a whole read shows matches
# only a row read whole; every filter's ``(%s IS NULL OR …)`` clause is inert when unset, so the
# statement is one static shape. Newest-first with an ``order_key`` tie-break, paged by keyset after
# the cursor's ``(started_at, order_key)``, so a row written between two reads moves no page. The
# tie-break is not ``run_id``: a cursor names its boundary row, and a facts-only row withholds its id.
_LIST_SQL = sql.SQL(
    "SELECT {columns}, whole FROM (SELECT *, {whole} AS whole FROM run_index) AS scoped "
    "WHERE (whole OR (%(key)s::text IS NULL AND preset_name = ANY(%(presets)s::text[]))) "
    "AND (%(preset)s::text IS NULL OR preset_name = %(preset)s) "
    "AND (%(version)s::int IS NULL OR (whole AND preset_version = %(version)s)) "
    "AND (%(f_principal)s::text IS NULL OR (whole AND principal = %(f_principal)s)) "
    "AND (%(session)s::text IS NULL OR (whole AND session_id = %(session)s)) "
    "AND (%(interaction)s::text IS NULL OR (whole AND interaction_id = %(interaction)s)) "
    "AND (%(outcome)s::text IS NULL OR outcome = %(outcome)s) "
    "AND (%(t0)s::timestamptz IS NULL OR started_at >= %(t0)s) "
    "AND (%(t1)s::timestamptz IS NULL OR started_at <= %(t1)s) "
    "AND (%(after_started)s::timestamptz IS NULL "
    "OR (started_at, order_key) < (%(after_started)s::timestamptz, %(after_key)s::uuid)) "
    "ORDER BY started_at DESC, order_key DESC LIMIT %(limit)s"
).format(columns=_COLUMNS, whole=_WHOLE)

_GET_SQL = sql.SQL("SELECT {columns} FROM run_index WHERE run_id = %s").format(columns=_COLUMNS)

# One statement per entry, and an entry per row read: the entries of a run together may pass the size one value or one
# message takes.
_ADD_CALL_SQL = "INSERT INTO run_calls (run_id, entry) SELECT run_id, %s::json FROM run_index WHERE run_id = %s"
_CALLS_SQL = "SELECT run_id, entry FROM run_calls WHERE run_id = ANY(%s) ORDER BY run_id, position"

# A usage's figures added to the row's, read from ``f``: a figure the usage lacks leaves the row's as it is, and a
# figure the row lacks takes the usage's.
_ADDED_FIGURES = sql.SQL(
    "cost_usd = COALESCE(run_index.cost_usd + f.cost_usd, run_index.cost_usd, f.cost_usd), "
    "input_tokens = COALESCE(run_index.input_tokens + f.input_tokens, run_index.input_tokens, f.input_tokens), "
    "output_tokens = COALESCE(run_index.output_tokens + f.output_tokens, run_index.output_tokens, f.output_tokens)"
)
_FIGURES_FROM = sql.SQL(
    "FROM (SELECT %s::double precision AS cost_usd, %s::bigint AS input_tokens, %s::bigint AS output_tokens) AS f"
)

_OUTCOME_SQL = sql.SQL(
    "UPDATE run_index SET outcome = %s, error = %s, ended_at = %s, trace_id = COALESCE(%s, trace_id), "
    "interaction_id = COALESCE(interaction_id, %s), "
    "resumed_interactions = COALESCE(%s::jsonb, resumed_interactions), "
    "attempts = COALESCE(%s::jsonb, attempts), "
    "connections = COALESCE(%s::jsonb, connections), "
    "{figures} {source} WHERE run_id = %s"
).format(figures=_ADDED_FIGURES, source=_FIGURES_FROM)

_ADD_USAGE_SQL = sql.SQL("UPDATE run_index SET {figures} {source} WHERE run_id = %s").format(
    figures=_ADDED_FIGURES, source=_FIGURES_FROM
)

# Whether a row naming the trace is one the reader reads whole.
_TRACE_READ_SQL = sql.SQL("SELECT 1 FROM run_index WHERE trace_id = %(trace_id)s AND {whole} LIMIT 1").format(
    whole=_WHOLE
)


def _scope_params(scope: RunScope) -> dict[str, Any]:
    return {
        "every": scope.every_row,
        "key": scope.key,
        "principal": scope.principal,
        "presets": list(scope.presets),
    }


class PostgresRunIndexStore:
    """Postgres implementation of the runs index."""

    @asynccontextmanager
    async def _cursor(self) -> AsyncIterator[Any]:
        async with (
            client_ctx(PostgresClient, component_store_settings(SKELETON_COMPONENT)) as pool,
            pool.connection() as conn,
            conn.cursor() as cur,
        ):
            yield cur

    async def insert_start(
        self,
        run_id: str,
        *,
        kind: RunKind,
        door: str,
        principal: str | None,
        key: str | None,
        tool_name: str,
        preset_name: str | None,
        preset_version: int | None,
        trace_id: str | None,
        interaction_id: str | None,
        started_at: str,
        session_id: str | None = None,
        turn: int | None = None,
    ) -> None:
        """Persist a run's START row (``insert_start_in``) on a pooled connection of its own."""
        async with self._cursor() as cur:
            await self.insert_start_in(
                cur,
                run_id,
                kind=kind,
                door=door,
                principal=principal,
                key=key,
                tool_name=tool_name,
                preset_name=preset_name,
                preset_version=preset_version,
                trace_id=trace_id,
                interaction_id=interaction_id,
                started_at=started_at,
                session_id=session_id,
                turn=turn,
            )

    async def insert_start_in(
        self,
        conn: Any,
        run_id: str,
        *,
        kind: RunKind,
        door: str,
        principal: str | None,
        key: str | None,
        tool_name: str | None,
        preset_name: str | None,
        preset_version: int | None,
        trace_id: str | None,
        interaction_id: str | None,
        started_at: str,
        session_id: str | None = None,
        turn: int | None = None,
        connections: Sequence[dict[str, Any]] = (),
    ) -> None:
        """Persist a run's START row in ``conn``'s transaction: ``outcome='running'``, ``ended_at`` NULL.

        ``interaction_id`` is the ambient resume origin when this dispatch is a
        continuation fire (``None`` otherwise); ``session_id`` and ``turn`` name a session turn's row,
        ``connections`` the ones it is known to use at its start.
        The ``run_id`` primary key makes a
        re-insert of the same run a loud duplicate — a caller bug, since each dispatch
        mints a fresh id.
        """
        await conn.execute(
            "INSERT INTO run_index "
            "(run_id, kind, door, principal, key, tool_name, preset_name, preset_version, trace_id, "
            "interaction_id, outcome, started_at, session_id, turn, connections) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'running', %s, %s, %s, %s)",
            (
                run_id,
                kind,
                door,
                principal,
                key,
                tool_name,
                preset_name,
                preset_version,
                trace_id,
                interaction_id,
                started_at,
                session_id,
                turn,
                Json(list(connections)),
            ),
        )

    async def session_usage(
        self, session_id: str, *, key: str | None
    ) -> tuple[int, int | None, int | None, float | None]:
        """A session's turns and their summed tokens and cost; with ``key`` the turn rows that key acted as alone.

        Each figure is ``None`` where no row holds a value of it, never ``0``.
        """
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT count(*), sum(input_tokens), sum(output_tokens), sum(cost_usd) FROM run_index "
                "WHERE session_id = %s AND kind = 'turn' AND (%s::text IS NULL OR key = %s)",
                (session_id, key, key),
            )
            turns, input_tokens, output_tokens, cost = await cur.fetchone()
        return (
            int(turns),
            None if input_tokens is None else int(input_tokens),
            None if output_tokens is None else int(output_tokens),
            None if cost is None else float(cost),
        )

    async def session_turns_of_key(self, session_id: str, key: str) -> set[int]:
        """The numbers of a session's turns whose row the key ``key`` acted as."""
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT turn FROM run_index WHERE session_id = %s AND kind = 'turn' AND key = %s",
                (session_id, key),
            )
            rows = await cur.fetchall()
        return {int(turn) for (turn,) in rows}

    async def update_outcome(
        self,
        run_id: str,
        outcome: RunOutcome,
        ended_at: str,
        *,
        error: str | None = None,
        trace_id: str | None = None,
        interaction_id: str | None = None,
        resumed_interactions: list[str] | None = None,
        attempts: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
        calls: list[dict[str, Any]] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        """Terminally update a run (``update_outcome_in``) on a pooled connection of its own."""
        async with self._cursor() as cur:
            await self.update_outcome_in(
                cur,
                run_id,
                outcome,
                ended_at,
                error=error,
                trace_id=trace_id,
                interaction_id=interaction_id,
                resumed_interactions=resumed_interactions,
                attempts=attempts,
                connections=connections,
                calls=calls,
                usage=usage,
            )

    async def update_outcome_in(
        self,
        conn: Any,
        run_id: str,
        outcome: RunOutcome,
        ended_at: str,
        *,
        error: str | None = None,
        trace_id: str | None = None,
        interaction_id: str | None = None,
        resumed_interactions: list[str] | None = None,
        attempts: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
        calls: list[dict[str, Any]] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        """Terminally update a run in ``conn``'s transaction: outcome, error, ``ended_at``, ids, figures.

        ``error`` is the text of a failed run's failure, ``None`` for any other outcome.
        ``trace_id`` is backfilled when one is now available. ``COALESCE(%s, trace_id)``
        keeps a trace id captured at START and only fills a NULL — a later NULL sample
        never clobbers a captured id. ``interaction_id`` (a park's sentinel id) fills the
        OPPOSITE way — ``COALESCE(interaction_id, %s)``, first-set wins — so a resume row
        keeps the ORIGIN id captured at START even when its own body parks again (a
        single-park lifecycle joins fully; a re-park's new id is deliberately not
        recorded, so deeper chains are not walkable by this column). ``resumed_interactions``
        is the parked ids this run resumed or took across its span, ``attempts`` each
        attempt's outcome and ``connections`` the connections it used; a ``None`` argument leaves
        its column as START wrote it via ``COALESCE``, so the terminal write never nulls the NOT NULL
        column. ``calls`` is nested calls' entries, added as
        ``append_calls_in`` adds them.
        ``usage`` is the run's reported usage, added to ``cost_usd``, ``input_tokens`` and
        ``output_tokens`` as ``add_usage_in`` adds it; a figure no usage reported stays NULL. A run the
        index does not hold is refused: its outcome would be lost.
        """
        resumed = Json(resumed_interactions) if resumed_interactions is not None else None
        recorded_attempts = Json(attempts) if attempts is not None else None
        recorded_connections = Json(connections) if connections is not None else None
        cur = await conn.execute(
            _OUTCOME_SQL,
            (
                outcome,
                error,
                ended_at,
                trace_id,
                interaction_id,
                resumed,
                recorded_attempts,
                recorded_connections,
                *_figures(usage),
                run_id,
            ),
        )
        _refuse_missing_run(cur, run_id)
        await self.append_calls_in(conn, run_id, calls or [])

    async def add_usage_in(self, conn: Any, run_id: str, usage: TokenUsage) -> None:
        """Add ``usage``'s figures to run ``run_id``'s in ``conn``'s transaction, before or after its terminal write.

        A run the index does not hold is refused: the usage would be lost.
        """
        cur = await conn.execute(_ADD_USAGE_SQL, (*_figures(usage), run_id))
        _refuse_missing_run(cur, run_id)

    async def append_calls_in(self, conn: Any, run_id: str, entries: list[dict[str, Any]]) -> None:
        """Append nested calls' ``entries``, in order, to run ``run_id``'s in ``conn``'s transaction, a row each.

        Before or after the run's terminal write. A run the index does not hold is refused: the entries would be lost.
        """
        for entry in entries:
            cur = await conn.execute(_ADD_CALL_SQL, (Json(entry, dumps=entry_json), run_id))
            _refuse_missing_run(cur, run_id)

    async def list(
        self, scope: RunScope, filter_: RunIndexFilter, *, limit: int, after: RunIndexCursor | None = None
    ) -> RunIndexPage:
        """A newest-first page of the rows ``scope`` reads that match ``filter_``, each with whether it is read whole.

        At most ``limit`` rows past ``after`` (from the newest without one), and the cursor of the next
        page when a row lies past this one.
        """
        params = {
            **_scope_params(scope),
            "preset": filter_.preset,
            "version": filter_.version,
            "f_principal": filter_.principal,
            "session": filter_.session,
            "interaction": filter_.interaction,
            "outcome": filter_.outcome,
            "t0": filter_.t0,
            "t1": filter_.t1,
            "after_started": after.started_at if after is not None else None,
            "after_key": after.order_key if after is not None else None,
            "limit": limit + 1,
        }
        async with self._cursor() as cur:
            await cur.execute(_LIST_SQL, params)
            rows = await cur.fetchall()
            calls = await _calls_of(cur, [r[0] for r in rows[:limit]])
        page = [ScopedRunRow(row=_row(r[:-1], calls), whole=bool(r[-1])) for r in rows[:limit]]
        if len(rows) <= limit:
            return RunIndexPage(rows=page, next=None)
        last = page[-1].row
        return RunIndexPage(
            rows=page, next=RunIndexCursor(started_at=datetime.fromisoformat(last.started_at), order_key=last.order_key)
        )

    async def get(self, run_id: str) -> RunRow | None:
        """The row of run ``run_id``; ``None`` when the index holds none."""
        async with self._cursor() as cur:
            await cur.execute(_GET_SQL, (run_id,))
            row = await cur.fetchone()
            if row is None:
                return None
            return _row(row, await _calls_of(cur, [run_id]))

    async def reads_trace(self, scope: RunScope, trace_id: str) -> bool:
        """Whether a row naming ``trace_id`` is one ``scope`` reads whole."""
        async with self._cursor() as cur:
            await cur.execute(_TRACE_READ_SQL, {**_scope_params(scope), "trace_id": trace_id})
            return await cur.fetchone() is not None

    async def prune(self, cutoff: datetime) -> int:
        """Delete every run whose ``started_at`` is strictly before ``cutoff``, but a row of a session that exists.

        A row of a session that exists lives with the session. Returns the number deleted.
        """
        async with self._cursor() as cur:
            await cur.execute(
                "DELETE FROM run_index WHERE started_at < %s AND (session_id IS NULL"
                " OR NOT EXISTS (SELECT 1 FROM sessions WHERE sessions.id = run_index.session_id))",
                (cutoff,),
            )
            return cur.rowcount


def _figures(usage: TokenUsage | None) -> tuple[float | None, int | None, int | None]:
    """``usage``'s figures in ``_FIGURES_FROM``'s order; none where no usage was reported."""
    figures = usage if usage is not None else TokenUsage()
    return figures.cost_usd, figures.input_tokens, figures.output_tokens


def _refuse_missing_run(cur: Any, run_id: str) -> None:
    """Refuse a write that found no row of run ``run_id``: what it carried would be lost."""
    if cur.rowcount == 0:
        raise LookupError(f"run {run_id} is not in the runs index")


async def _calls_of(cur: Any, run_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """The nested calls' entries of each run of ``run_ids``, in the order they were written."""
    await cur.execute(_CALLS_SQL, (run_ids,))
    calls: dict[str, list[dict[str, Any]]] = {run_id: [] for run_id in run_ids}
    for run_id, entry in await cur.fetchall():
        calls[run_id].append(entry)
    return calls


def _row(row: Any, calls: dict[str, list[dict[str, Any]]]) -> RunRow:
    (
        run_id,
        kind,
        door,
        principal,
        key,
        tool_name,
        preset_name,
        preset_version,
        trace_id,
        session_id,
        turn,
        interaction_id,
        outcome,
        error,
        started_at,
        ended_at,
        cost_usd,
        input_tokens,
        output_tokens,
        attempts,
        connections,
        resumed_interactions,
        order_key,
    ) = row
    return RunRow(
        run_id=run_id,
        kind=kind,
        door=door,
        principal=principal,
        key=key,
        tool_name=tool_name,
        preset_name=preset_name,
        preset_version=preset_version,
        trace_id=trace_id,
        session_id=session_id,
        turn=turn,
        interaction_id=interaction_id,
        outcome=outcome,
        error=error,
        started_at=_iso(started_at),
        ended_at=_iso(ended_at) if ended_at is not None else None,
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        attempts=list(attempts),
        calls=calls[run_id],
        connections=list(connections),
        resumed_interactions=list(resumed_interactions),
        order_key=str(order_key),
    )


def _iso(value: Any) -> str:
    """Render a DB ``timestamptz`` as an ISO string.

    Tolerates a store/fake that already yields a string.
    """
    return value if isinstance(value, str) else value.isoformat()


def get_run_index_store() -> PostgresRunIndexStore:
    """The process runs-index store.

    A plain constructor (the store holds no state — the pool is app-owned); a function so
    consumers and tests reach it through one seam.
    """
    return PostgresRunIndexStore()
