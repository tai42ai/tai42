"""The operator doors over the states pending-save outbox: list, retry, discard.

A failed pending save holds its subjects (every reader and run entry on them is refused) until an
operator retries it — after repairing its cause — or discards it. A save holding what a
conversation turn holds for its reply's outcome is listed while it awaits it and may be discarded.
Shared by the HTTP routes, the CLI and the MCP projection.
"""

from __future__ import annotations

from typing import Any, NoReturn

from tai42_skeleton.operations import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    NotSupportedError,
    ValidationRejectedError,
)
from tai42_skeleton.operations._paging import page_limit, read_cursor
from tai42_skeleton.operations.decorator import operation
from tai42_skeleton.operations.response_models.states_outbox import (
    StatePendingSave,
    StatePendingSaveCall,
    StatePendingSaveDiscarded,
    StatePendingSaveRetried,
    StatePendingSavesPage,
    StatePendingSaveSubject,
)
from tai42_skeleton.operations.states_door import states_door, states_facet
from tai42_skeleton.states.outbox.models import PENDING_SAVES_FILTERS, OutboxRow, PendingSavesFilter
from tai42_skeleton.states.store import make_row_cursor, split_row_cursor

_MAX_PAGE_SIZE = 200


def _row_id(value: str) -> int:
    try:
        row_id = int(value)
    except (TypeError, ValueError):
        raise ValidationRejectedError(f"a pending save id is an integer, got {value!r}") from None
    if row_id < 1:
        raise ValidationRejectedError(f"a pending save id is a positive integer, got {value!r}")
    return row_id


def _written_subjects(row: OutboxRow) -> list[StatePendingSaveSubject]:
    """The subjects a save writes: its staged subjects, else the subjects of the writes it holds."""
    if row.subjects:
        return [StatePendingSaveSubject(state=s.state, subject=s.canonical) for s in row.subjects]
    return [
        StatePendingSaveSubject(state=item.write.state, subject=item.write.subject)
        for item in row.records
        if item.write is not None
    ]


def pending_save_view(row: OutboxRow) -> dict[str, Any]:
    """A pending save as the doors serve it: no record data, no call arguments."""
    return StatePendingSave(
        id=str(row.id),
        status=row.status,
        landed_status=row.landed_status,
        run_id=row.run_id,
        states=list(row.states),
        subjects=_written_subjects(row),
        calls=[StatePendingSaveCall(kind=c.kind, target=c.target) for c in row.calls],
        attempts=row.attempts,
        last_error=row.last_error,
        failed_phase=row.failed_phase,
        created_at=row.created_at,
        failed_at=row.failed_at,
    ).model_dump(mode="json")


async def _failed_or_raise(row_id: int) -> NoReturn:
    """Raise the door's refusal for a save the action does not take: 404 when gone, 409 otherwise."""
    with states_door():
        current = await states_facet().get_pending_save(row_id)
    if current is None:
        raise NotFoundError(f"no pending save {row_id}")
    if current.status == "awaiting_outcome":
        raise ConflictError(f"pending save {row_id} holds writes awaiting a reply's outcome; it is not failed")
    if current.status == "parked":
        raise ConflictError(f"pending save {row_id} holds writes of a parked turn; it is not failed")
    raise ConflictError(f"pending save {row_id} is not failed")


@operation(
    summary="List pending state saves",
    tags=["states"],
    errors=[BadRequestError, NotSupportedError, ValidationRejectedError],
    response_model=StatePendingSavesPage,
)
async def list_state_pending_saves(
    status: PendingSavesFilter | None = None, page_size: int = 50, cursor: str | None = None
) -> dict[str, Any]:
    """Outstanding pending state saves newest first, with the outstanding, failed, awaiting-outcome and parked totals.

    ``status`` ``failed`` lists the failed saves only; ``awaiting_outcome`` the saves holding what
    conversation turns hold until their replies reach their first announced delivery status;
    ``parked`` the saves holding what turns that parked held, which wait for the resumed turn's reply
    and hold nothing up meanwhile; ``outstanding`` (or none) every save still outstanding. A page
    holds at most ``page_size`` saves, capped at the door's largest page, never refused above it; a
    ``page_size`` below 1 is a 400. ``cursor`` continues from a page's ``next_cursor``.
    """
    if status is not None and status not in PENDING_SAVES_FILTERS:
        *head, last = (repr(name) for name in PENDING_SAVES_FILTERS)
        raise ValidationRejectedError(f"status is {', '.join(head)} or {last}, got {status!r}")
    limit = page_limit(page_size, max_page_size=_MAX_PAGE_SIZE)
    before = read_cursor(cursor, split_row_cursor)
    with states_door():
        rows, counts = await states_facet().list_pending_saves(status=status, limit=limit, before=before)
    return {
        "items": [pending_save_view(row) for row in rows],
        "next_cursor": make_row_cursor(rows[-1].id) if len(rows) == limit else None,
        "outstanding": sum(counts.values()),
        "failed": counts.get("failed", 0),
        "awaiting_outcome": counts.get("awaiting_outcome", 0),
        "parked": counts.get("parked", 0),
    }


@operation(
    summary="Retry a failed pending state save",
    tags=["states"],
    destructive=False,
    errors=[NotSupportedError, ValidationRejectedError, NotFoundError, ConflictError],
    response_model=StatePendingSaveRetried,
)
async def retry_state_pending_save(id: str) -> dict[str, Any]:  # noqa: A002 - the door's path parameter
    """Requeue a failed pending save and apply its records now; answer its status after that.

    ``applied`` when the save landed whole and is gone; ``pending`` while its records wait behind an
    older save, for a subject another write holds, or for the next try after a failure that may pass;
    ``calls`` or ``running`` while its calls are queued or running; ``failed`` when it failed again.
    ``last_error`` is the last failure recorded since the retry, ``null`` when there is none.
    """
    row_id = _row_id(id)
    with states_door():
        outcome = await states_facet().retry_pending_save(row_id)
    if not outcome.requeued:
        await _failed_or_raise(row_id)
    if outcome.row is None:
        return {"id": str(row_id), "status": "applied", "last_error": None}
    return {"id": str(row_id), "status": outcome.row.status, "last_error": outcome.row.last_error}


@operation(
    summary="Discard a failed pending state save or one held for a reply's outcome",
    tags=["states"],
    destructive=True,
    errors=[NotSupportedError, ValidationRejectedError, NotFoundError, ConflictError],
    response_model=StatePendingSaveDiscarded,
)
async def discard_state_pending_save(id: str) -> dict[str, Any]:  # noqa: A002 - the door's path parameter
    """Drop a failed pending save, or one held for its turn's reply (awaiting or parked), for good.

    What it has not applied is dropped; records already applied stay.
    """
    from tai42_skeleton.access_control.user import request_identity

    row_id = _row_id(id)
    principal, _restricted = request_identity()
    with states_door():
        discarded = await states_facet().discard_pending_save(row_id, principal=principal)
    if discarded is None:
        await _failed_or_raise(row_id)
    return {"discarded": str(row_id)}
