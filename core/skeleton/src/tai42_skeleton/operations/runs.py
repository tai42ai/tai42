"""Runs-index read, export and retention operations — ``/api/runs``.

The platform-side enumeration of runs, sourced from the skeleton's own ``run_index`` table (NOT
the observability vendor): a paginated, filterable list, its unpaged export and the retention
prune.

The list and the export read under the caller's scope, decided on the server from the bound
identity: the caller's own rows and the rows of the presets the one ownership check lets it read
— a restricted key its own rows alone, those whose ``key`` it is; with access control off one
principal, whose every row is. A row the caller is not the principal of comes as its facts only.
Every filter matches only what the caller reads of a row, so none widens the scope; a page
outside it is the empty page, never a refusal. No role widens the scope.

The prune is a deployment-wide destructive purge, so it is ``fenced`` (admin only), mirroring the
checkpoint-retention sweep. With the skeleton Postgres component unconfigured the surface is
cleanly OFF: the list is the empty page, the export is empty, and the prune reports a store-off
skip.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field
from tai42_contract.access_control import acting_principal
from tai42_kit.db import component_store_configured

from tai42_skeleton.access_control.user import restricted_identity
from tai42_skeleton.db.discovery import SKELETON_COMPONENT
from tai42_skeleton.operations._paging import page_limit, read_cursor
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.errors import BadRequestError, PayloadTooLargeError
from tai42_skeleton.operations.response_models.runs import RunsPage, RunsPruneResult
from tai42_skeleton.ownership.check import acts_as_every_owner
from tai42_skeleton.runs.models import (
    RunIndexCursor,
    RunIndexFilter,
    RunOutcome,
    RunScope,
    ScopedRunRow,
)
from tai42_skeleton.runs.settings import run_index_settings, runs_export_settings
from tai42_skeleton.runs.store import get_run_index_store

#: The page the list door serves when a caller names no ``page_size``.
DEFAULT_RUNS_PAGE_SIZE = 50


class RunsFilterQuery(BaseModel):
    """The runs-index filters the list and the export both take."""

    preset: str | None = Field(default=None, description="Filter to one preset name.")
    version: int | None = Field(default=None, description="Filter to one preset version of the caller's own rows.")
    principal: str | None = Field(
        default=None, description="Filter to the caller's own rows of one principal (the account a run acted as)."
    )
    session: str | None = Field(default=None, description="Filter to the caller's own turn rows of one session.")
    interaction: str | None = Field(
        default=None,
        description=(
            "Filter to one park lifecycle by interaction id — the caller's own parked dispatch's row "
            "and every resume dispatch's row. A row keeps the first question it carries: a run resumed from "
            "one question and stopped on another stays under the first, and the second question's id finds "
            "only the rows of its own answer."
        ),
    )
    outcome: RunOutcome | None = Field(default=None, description="Filter to one outcome.")
    t0: AwareDatetime | None = Field(
        default=None,
        alias="from",
        description="Inclusive lower bound on the run start as an ISO-8601 instant with its zone (Z or an offset).",
    )
    t1: AwareDatetime | None = Field(
        default=None,
        alias="to",
        description="Inclusive upper bound on the run start as an ISO-8601 instant with its zone (Z or an offset).",
    )


class RunsListQuery(RunsFilterQuery):
    """The runs-index list door's filters + paging."""

    cursor: str | None = Field(default=None, description="The next_cursor of a prior page; the first page has none.")
    page_size: int = Field(
        default=DEFAULT_RUNS_PAGE_SIZE,
        ge=1,
        description="Items per page; clamped to the deployment cap, never refused.",
    )


def _whole_read_scope() -> RunScope:
    """Whose rows the caller reads whole, from the bound identity."""
    if acts_as_every_owner():
        return RunScope(every_row=True)
    restricted = restricted_identity()
    if restricted is not None:
        return RunScope(key=restricted)
    return RunScope(principal=acting_principal())


async def _list_scope() -> RunScope:
    """Whose rows the caller lists: those it reads whole, and, unrestricted, the rows of the presets it reads."""
    scope = _whole_read_scope()
    if scope.every_row or scope.key is not None:
        return scope
    from tai42_skeleton.presets.ownership import readable_preset_names

    return replace(scope, presets=tuple(sorted(await readable_preset_names())))


def _facts_view(scoped: ScopedRunRow) -> dict[str, Any]:
    """The facts of a row every reader of it reads: its kind, door, preset, outcome, cost and times."""
    row = scoped.row
    return {
        "kind": row.kind,
        "door": row.door,
        "preset": row.preset_name,
        "outcome": row.outcome,
        "costUsd": row.cost_usd,
        "inputTokens": row.input_tokens,
        "outputTokens": row.output_tokens,
        "startedAt": row.started_at,
        "endedAt": row.ended_at,
    }


def _row_view(scoped: ScopedRunRow) -> dict[str, Any]:
    """The list-row wire view: the whole row to its principal, its facts alone to any other reader.

    The whole row adds its id, a failed run's ``error`` text, its principal and key, the tool it
    dispatched, the preset version, the ``traceId`` a client deep-links to the observability trace
    view with (``None`` when the run has no trace), the session and turn of a turn row, the
    ``interactionId`` lifecycle key joining a parked run's row with every resume dispatch's row (the
    first question the row carries: a run resumed from one question and stopped on another stays under
    the first, and the second question's id is on the rows of its own answer alone), the
    attempts, the nested calls, the connections the run used and the parked ids it resumed or took
    across its span.
    """
    facts = _facts_view(scoped)
    if not scoped.whole:
        return facts
    row = scoped.row
    return {
        "runId": row.run_id,
        **facts,
        "error": row.error,
        "principal": row.principal,
        "key": row.key,
        "tool": row.tool_name,
        "version": row.preset_version,
        "traceId": row.trace_id,
        "session": row.session_id,
        "turn": row.turn,
        "interactionId": row.interaction_id,
        "attempts": row.attempts,
        "calls": row.calls,
        "connections": row.connections,
        "resumedInteractions": row.resumed_interactions,
    }


def _run_filter(
    preset: str | None,
    version: int | None,
    principal: str | None,
    session: str | None,
    interaction: str | None,
    outcome: RunOutcome | None,
    t0: datetime | None,
    t1: datetime | None,
) -> RunIndexFilter:
    """The store filter the list and the export read."""
    return RunIndexFilter(
        preset=preset,
        version=version,
        principal=principal,
        session=session,
        interaction=interaction,
        outcome=outcome,
        t0=t0,
        t1=t1,
    )


@operation(
    summary="List platform runs",
    tags=["runs"],
    errors=[BadRequestError],
    request_model=RunsListQuery,
    response_model=RunsPage,
)
async def list_runs(
    preset: str | None,
    version: int | None,
    principal: str | None,
    session: str | None,
    interaction: str | None,
    outcome: RunOutcome | None,
    t0: AwareDatetime | None,
    t1: AwareDatetime | None,
    cursor: str | None,
    page_size: int = DEFAULT_RUNS_PAGE_SIZE,
) -> dict:
    """A newest-first, filterable page of the runs index under the caller's scope, after ``cursor``.

    ``next_cursor`` is ``None`` on the last page. With the store OFF the honest answer is the empty page.
    A ``cursor`` no page returned is a 400. Over HTTP, a query the door's model refuses (a filter of the
    wrong type, an unknown ``outcome``, a time bound that is no ISO-8601 instant or names no zone, a
    ``page_size`` below 1) is a 422 naming its members, the store ON or OFF; as a tool call, a ``page_size``
    below 1 is a 400, and an unknown ``outcome`` or a time bound with no zone is refused by the tool's input
    schema before the store is read.
    """
    limit = page_limit(page_size, max_page_size=run_index_settings().max_page_size)
    after = read_cursor(cursor, RunIndexCursor.from_token)
    run_filter = _run_filter(preset, version, principal, session, interaction, outcome, t0, t1)
    if not component_store_configured(SKELETON_COMPONENT):
        return {"items": [], "next_cursor": None}

    page = await get_run_index_store().list(await _list_scope(), run_filter, limit=limit, after=after)
    return {
        "items": [_row_view(r) for r in page.rows],
        "next_cursor": page.next.to_token() if page.next is not None else None,
    }


async def export_run_views(
    preset: str | None,
    version: int | None,
    principal: str | None,
    session: str | None,
    interaction: str | None,
    outcome: RunOutcome | None,
    t0: datetime | None,
    t1: datetime | None,
) -> list[dict[str, Any]]:
    """Every row of the list under the caller's scope and filters, unpaged, in the list's views and order.

    Raises :class:`PayloadTooLargeError` when more rows match than ``TAI_RUNS_EXPORT_MAX_ROWS``: an
    export is never cut. Empty with the store OFF.
    """
    run_filter = _run_filter(preset, version, principal, session, interaction, outcome, t0, t1)
    if not component_store_configured(SKELETON_COMPONENT):
        return []
    bound = runs_export_settings().max_rows
    page = await get_run_index_store().list(await _list_scope(), run_filter, limit=bound)
    if page.next is not None:
        raise PayloadTooLargeError(f"the export exceeds TAI_RUNS_EXPORT_MAX_ROWS ({bound}); narrow the filters")
    return [_row_view(r) for r in page.rows]


async def caller_reads_trace(trace_id: str) -> bool:
    """Whether the caller reads, whole, a row of the index whose ``trace_id`` is ``trace_id``.

    The row's principal through their account or an unrestricted key, and the restricted key the
    row's ``key`` names; ``False`` for every other caller, for a trace no row names and with the
    store OFF.
    """
    if not component_store_configured(SKELETON_COMPONENT):
        return False
    return await get_run_index_store().reads_trace(_whole_read_scope(), trace_id)


@operation(
    summary="Prune the platform runs index",
    tags=["runs"],
    destructive=True,
    reload_gated=True,
    response_model=RunsPruneResult,
)
async def prune_runs() -> dict:
    """Delete runs-index rows older than the configured retention window; return the window and count pruned.

    A row of a session that exists lives with the session.

    A no-op (nothing deleted) when the store is OFF or ``TAI_RUNS_INDEX_RETENTION_DAYS``
    is unset — each reported in ``skipped``, mirroring the checkpoint-retention sweep's
    disabled-retention posture (unset = rows kept forever).
    """
    if not component_store_configured(SKELETON_COMPONENT):
        return {
            "retention_days": None,
            "pruned_count": 0,
            "skipped": "the runs-index store is not configured (skeleton Postgres component unset)",
        }

    retention_days = run_index_settings().retention_days
    if retention_days is None:
        return {
            "retention_days": None,
            "pruned_count": 0,
            "skipped": "retention disabled (TAI_RUNS_INDEX_RETENTION_DAYS unset); runs are kept forever",
        }

    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    pruned = await get_run_index_store().prune(cutoff)
    return {"retention_days": retention_days, "pruned_count": pruned, "cutoff": cutoff.isoformat()}
