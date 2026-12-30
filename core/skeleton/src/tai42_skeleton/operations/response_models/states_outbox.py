"""Response models for the states pending-save outbox operations (``/api/state-pending-saves*``)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field
from tai42_contract.states import (
    StateSubject,
)

from tai42_skeleton.operations._paging import PageCursor, page_size_field
from tai42_skeleton.states.outbox.models import PendingSavesFilter, RowStatus

#: Saves a page of the listing holds when the request names no ``page_size``.
DEFAULT_PENDING_SAVES_PAGE_SIZE = 50


class StatePendingSavesQuery(BaseModel):
    """The page of outstanding pending saves to read: those in one ``status``, or every one."""

    status: PendingSavesFilter | None = Field(
        default=None,
        description=(
            "`failed`, `awaiting_outcome` or `parked` keeps the saves in that status alone; `outstanding`, or "
            "none, keeps every one."
        ),
    )
    page_size: int = page_size_field("Saves", DEFAULT_PENDING_SAVES_PAGE_SIZE)
    cursor: PageCursor = None


class StatePendingSaveSubject(BaseModel):
    """One subject a pending save writes, under its ``state``."""

    state: str
    subject: StateSubject


class StatePendingSaveCall(BaseModel):
    """One call a pending save runs after its records apply: its call ``kind`` and what it calls."""

    kind: str
    target: str


class StatePendingSave(BaseModel):
    """One outstanding pending state save, without its record data or call arguments.

    ``status`` is ``awaiting_outcome`` (writes and calls a conversation turn holds until its reply
    reaches its first announced delivery status; an operator may discard it), ``parked`` (what a
    turn that parked held, waiting for the resumed turn's reply and holding nothing up meanwhile; an
    operator may discard it), ``pending`` (records not yet applied), ``calls`` (records applied,
    calls queued), ``running`` (a call is running) or ``failed`` (held until an operator retries or
    discards it; ``failed_phase`` says which part failed). ``landed_status`` is the delivery status
    a held save was released with, ``null`` for any other save. ``run_id`` is the runs-index row of the
    run the save was committed in, ``null`` where it was committed in no dispatch's scope.
    """

    id: str
    status: RowStatus
    landed_status: str | None
    run_id: str | None
    states: list[str]
    subjects: list[StatePendingSaveSubject]
    calls: list[StatePendingSaveCall]
    attempts: int
    last_error: str | None
    failed_phase: Literal["records", "calls"] | None
    created_at: datetime
    failed_at: datetime | None


class StatePendingSavesPage(BaseModel):
    """One page of pending saves, newest first, with the totals of every outstanding, failed, awaiting and parked save.

    ``outstanding`` counts every save, the failed, awaiting and parked ones included. ``next_cursor`` is the
    cursor the next page reads from, ``null`` on the last page.
    """

    items: list[StatePendingSave]
    next_cursor: str | None
    outstanding: int
    failed: int
    awaiting_outcome: int
    parked: int


class StatePendingSaveRetried(BaseModel):
    """A retried pending save's state after its records phase.

    ``applied`` — it landed whole and is gone; ``pending`` — its records are not applied yet: it waits
    behind an older save, for a subject another write holds, or for its next try after a failure that
    may pass; ``calls`` / ``running`` — its records applied and its calls are queued or running;
    ``failed`` — it failed again. ``last_error`` is the last failure recorded since the retry, ``null`` when
    there is none.
    """

    id: str
    status: Literal["applied", "pending", "calls", "running", "failed"]
    last_error: str | None


class StatePendingSaveDiscarded(BaseModel):
    """A discarded pending save's id."""

    discarded: str
