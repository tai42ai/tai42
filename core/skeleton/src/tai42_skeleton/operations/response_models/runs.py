"""Response models for the runs operations: the runs page and the prune result."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from tai42_skeleton.runs.models import RunKind, RunOutcome


class RunView(BaseModel):
    """One platform-runs-index row as the caller reads it.

    Every reader of a row reads its facts: ``kind``, ``door``, ``preset``, ``outcome``, the cost
    figures and the times. Its principal reads it whole; ``tool`` (the tool a dispatch's run
    dispatched, ``null`` on a turn row) and the other fields only a whole read carries are absent
    from a facts-only row. ``error`` is the failure's text on a run whose ``outcome`` is ``error``
    (``null`` on every other), each character the index cannot hold replaced by U+FFFD. ``traceId``
    deep-links the observability trace (``null`` when the run opened none); ``interactionId`` is the first
    question the row carries, the one the run stopped on or the one it was resumed from: a run resumed from
    one question and stopped on another stays under the first, and the second question's id finds only the
    rows of its own answer; ``endedAt`` is ``null`` while the run is still running; ``calls`` is
    one entry per nested call the run made, flat at every depth, in the order they ended,
    ``call_id`` the engine's own id of the call (``null`` where no engine made it): an entry's cost
    holds the cost of the calls inside it, so the entries' costs are never summed;
    ``resumedInteractions`` is the parked ids this run resumed or took across its span.
    """

    runId: str | None = None
    kind: RunKind
    door: str
    principal: str | None = None
    key: str | None = None
    tool: str | None = None
    preset: str | None = None
    version: int | None = None
    outcome: RunOutcome
    error: str | None = None
    startedAt: str
    endedAt: str | None = None
    costUsd: float | None = None
    inputTokens: int | None = None
    outputTokens: int | None = None
    traceId: str | None = None
    session: str | None = None
    turn: int | None = None
    interactionId: str | None = None
    attempts: list[dict[str, Any]] | None = None
    calls: list[dict[str, Any]] | None = None
    connections: list[dict[str, Any]] | None = None
    resumedInteractions: list[str] | None = None


class RunsExport(BaseModel):
    """The runs-index export as JSON: every row under the caller's scope and filters, unpaged."""

    items: list[RunView]


class RunsPage(BaseModel):
    """One page of the platform runs index; ``next_cursor`` is ``null`` on the last page."""

    items: list[RunView]
    next_cursor: str | None


class RunsPruneResult(BaseModel):
    """The runs-index prune report.

    ``skipped`` is present ONLY on a no-op branch (store off or retention unset);
    ``cutoff`` is present ONLY on a real prune (the ISO cutoff older than which
    rows were deleted).
    """

    retention_days: int | None = None
    pruned_count: int
    skipped: str | None = None
    cutoff: str | None = None
