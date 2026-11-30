"""Postgres-backed store for the runs index (the ``run_index`` table).

Mirrors the versioned-document store's transport idiom: Postgres is reached through
the app-pooled ``PostgresClient`` bound to the skeleton component, so it shares one
pool per DSN with the other durable stores and is closed centrally at shutdown. It is
a flat, append-then-terminally-update log — no versioning, no cache — since a run row
is written once at dispatch start and updated once at completion.

The list query carries the reader's scope and uses the STATIC optional-filter idiom
``(%s IS NULL OR col = %s)`` for every filter, so the SQL text is invariant regardless of
which filters are set and a caller never assembles SQL per request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from tai42_contract.monitoring import TokenUsage
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.postgres import Json, PostgresClient
from tai42_kit.db import component_store_settings

from tai42_skeleton.db import SKELETON_COMPONENT
from tai42_skeleton.runs.models import RunIndexFilter, RunKind, RunOutcome, RunRow, RunScope, ScopedRunRow

_COLUMNS = (
    "run_id, kind, door, principal, key, preset_name, preset_version, trace_id, session_id, turn, "
    "interaction_id, outcome, started_at, ended_at, cost_usd, input_tokens, output_tokens, attempts, "
    "calls, connections, resumed_interactions"
)

# Whether the reader reads a row whole: every row, the rows whose ``key`` a restricted reader is, or
# the rows whose ``principal`` an unrestricted reader is. ``COALESCE`` reads a NULL comparison (no
# principal on either side) as false.
_WHOLE = (
    "COALESCE(%(every)s::boolean OR (%(key)s::text IS NOT NULL AND key = %(key)s) "
    "OR (%(key)s::text IS NULL AND principal = %(principal)s::text), false)"
)

# The list statement under the reader's scope: the rows it reads whole, and, for an unrestricted
# reader, the rows of the presets it reads. Each filter on a field only a whole read shows matches
# only a row read whole; every filter's ``(%s IS NULL OR …)`` clause is inert when unset, so the
# statement is one static shape. Newest-first with a ``run_id`` tiebreak, so paging is
# deterministic across equal ``started_at``.
_LIST_SQL = (
    f"SELECT {_COLUMNS}, whole FROM (SELECT *, {_WHOLE} AS whole FROM run_index) AS scoped "  # noqa: S608 -- constant fragments
    "WHERE (whole OR (%(key)s::text IS NULL AND preset_name = ANY(%(presets)s::text[]))) "
    "AND (%(preset)s::text IS NULL OR preset_name = %(preset)s) "
    "AND (%(version)s::int IS NULL OR (whole AND preset_version = %(version)s)) "
    "AND (%(f_principal)s::text IS NULL OR (whole AND principal = %(f_principal)s)) "
    "AND (%(session)s::text IS NULL OR (whole AND session_id = %(session)s)) "
    "AND (%(interaction)s::text IS NULL OR (whole AND interaction_id = %(interaction)s)) "
    "AND (%(outcome)s::text IS NULL OR outcome = %(outcome)s) "
    "AND (%(t0)s::timestamptz IS NULL OR started_at >= %(t0)s) "
    "AND (%(t1)s::timestamptz IS NULL OR started_at <= %(t1)s) "
    "ORDER BY started_at DESC, run_id DESC LIMIT %(limit)s OFFSET %(offset)s"
)

_GET_SQL = f"SELECT {_COLUMNS} FROM run_index WHERE run_id = %s"  # noqa: S608 -- constant fragment

# Whether a row naming the trace is one the reader reads whole.
_TRACE_READ_SQL = f"SELECT 1 FROM run_index WHERE trace_id = %(trace_id)s AND {_WHOLE} LIMIT 1"  # noqa: S608 -- constant fragment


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
        preset_name: str | None,
        preset_version: int | None,
        trace_id: str | None,
        interaction_id: str | None,
        started_at: str,
    ) -> None:
        """Persist a run's START row: ``outcome='running'``, ``ended_at`` NULL.

        ``interaction_id`` is the ambient resume origin when this dispatch is a
        continuation fire (``None`` otherwise). The ``run_id`` primary key makes a
        re-insert of the same run a loud duplicate — a caller bug, since each dispatch
        mints a fresh id.
        """
        async with self._cursor() as cur:
            await cur.execute(
                "INSERT INTO run_index "
                "(run_id, kind, door, principal, key, preset_name, preset_version, trace_id, interaction_id, "
                "outcome, started_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'running', %s)",
                (
                    run_id,
                    kind,
                    door,
                    principal,
                    key,
                    preset_name,
                    preset_version,
                    trace_id,
                    interaction_id,
                    started_at,
                ),
            )

    async def update_outcome(
        self,
        run_id: str,
        outcome: RunOutcome,
        ended_at: str,
        *,
        trace_id: str | None = None,
        interaction_id: str | None = None,
        resumed_interactions: list[str] | None = None,
        attempts: list[dict[str, Any]] | None = None,
        connections: list[dict[str, Any]] | None = None,
        usage: TokenUsage | None = None,
    ) -> None:
        """Terminally update a run: outcome, ``ended_at``, BACKFILLED ``trace_id``, ids, attempts, connections, usage.

        ``trace_id`` is backfilled when one is now available. ``COALESCE(%s, trace_id)``
        keeps a trace id captured at START and only fills a NULL — a later NULL sample
        never clobbers a captured id. ``interaction_id`` (a park's sentinel id) fills the
        OPPOSITE way — ``COALESCE(interaction_id, %s)``, first-set wins — so a resume row
        keeps the ORIGIN id captured at START even when its own body parks again (a
        single-park lifecycle joins fully; a re-park's new id is deliberately not
        recorded, so deeper chains are not walkable by this column). ``resumed_interactions``
        is the parked ids this run resumed or took across its span, ``attempts`` each
        attempt's outcome and ``connections`` the connections it used; a ``None`` argument leaves
        its column at its START default (``[]``)
        via ``COALESCE``, so the terminal write only ever sets it, never nulls the NOT NULL column.
        ``usage`` is the run's reported usage, written to ``cost_usd``, ``input_tokens`` and
        ``output_tokens``; a figure it lacks, or no ``usage``, is written NULL.
        """
        resumed = Json(resumed_interactions) if resumed_interactions is not None else None
        recorded_attempts = Json(attempts) if attempts is not None else None
        recorded_connections = Json(connections) if connections is not None else None
        figures = usage if usage is not None else TokenUsage()
        async with self._cursor() as cur:
            await cur.execute(
                "UPDATE run_index SET outcome = %s, ended_at = %s, trace_id = COALESCE(%s, trace_id), "
                "interaction_id = COALESCE(interaction_id, %s), "
                "resumed_interactions = COALESCE(%s::jsonb, resumed_interactions), "
                "attempts = COALESCE(%s::jsonb, attempts), "
                "connections = COALESCE(%s::jsonb, connections), "
                "cost_usd = %s, input_tokens = %s, output_tokens = %s WHERE run_id = %s",
                (
                    outcome,
                    ended_at,
                    trace_id,
                    interaction_id,
                    resumed,
                    recorded_attempts,
                    recorded_connections,
                    figures.cost_usd,
                    figures.input_tokens,
                    figures.output_tokens,
                    run_id,
                ),
            )

    async def list(
        self, scope: RunScope, filter_: RunIndexFilter, *, limit: int, offset: int = 0
    ) -> list[ScopedRunRow]:
        """A newest-first slice of the rows ``scope`` reads that match ``filter_``, each with whether it is read whole.

        ``limit`` rows from ``offset``.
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
            "limit": limit,
            "offset": offset,
        }
        async with self._cursor() as cur:
            await cur.execute(_LIST_SQL, params)
            rows = await cur.fetchall()
        return [ScopedRunRow(row=_row(r[:-1]), whole=bool(r[-1])) for r in rows]

    async def get(self, run_id: str) -> RunRow | None:
        """The row of run ``run_id``; ``None`` when the index holds none."""
        async with self._cursor() as cur:
            await cur.execute(_GET_SQL, (run_id,))
            row = await cur.fetchone()
        return _row(row) if row is not None else None

    async def reads_trace(self, scope: RunScope, trace_id: str) -> bool:
        """Whether a row naming ``trace_id`` is one ``scope`` reads whole."""
        async with self._cursor() as cur:
            await cur.execute(_TRACE_READ_SQL, {**_scope_params(scope), "trace_id": trace_id})
            return await cur.fetchone() is not None

    async def prune(self, cutoff: datetime) -> int:
        """Delete every run whose ``started_at`` is strictly before ``cutoff``.

        Returns the number deleted.
        """
        async with self._cursor() as cur:
            await cur.execute("DELETE FROM run_index WHERE started_at < %s", (cutoff,))
            return cur.rowcount


def _row(row: Any) -> RunRow:
    (
        run_id,
        kind,
        door,
        principal,
        key,
        preset_name,
        preset_version,
        trace_id,
        session_id,
        turn,
        interaction_id,
        outcome,
        started_at,
        ended_at,
        cost_usd,
        input_tokens,
        output_tokens,
        attempts,
        calls,
        connections,
        resumed_interactions,
    ) = row
    return RunRow(
        run_id=run_id,
        kind=kind,
        door=door,
        principal=principal,
        key=key,
        preset_name=preset_name,
        preset_version=preset_version,
        trace_id=trace_id,
        session_id=session_id,
        turn=turn,
        interaction_id=interaction_id,
        outcome=outcome,
        started_at=_iso(started_at),
        ended_at=_iso(ended_at) if ended_at is not None else None,
        cost_usd=cost_usd,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        attempts=list(attempts),
        calls=list(calls),
        connections=list(connections),
        resumed_interactions=list(resumed_interactions),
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
