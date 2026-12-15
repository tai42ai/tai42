"""Settling what a turn holds for its reply's outcome: release, unmade finish, park, move and re-arm.

:func:`release_outcome_writes` runs when a reply reaches its first announced delivery status: in one
transaction it locks the turn's held rows, sets the status on every held write's input and every held
call's arguments under :data:`~tai42_contract.states.OUTCOME_STATUS_KEY`, and turns each row into an
ordinary pending save — so only the first status counts and a second release finds nothing held —
then starts applying each released row as any enqueued save is.

:func:`finish_outcome_writes_unmade` deletes a turn's held rows when the turn ends without a reply
whose outcome could be reported. :func:`park_outcome_writes` parks a turn's awaiting rows when its
reply is left to a later execution, so nothing waits on them meanwhile. :func:`rekey_outcome_writes`
moves a turn's held rows, parked, to the turn whose reply now carries them, and
:func:`rearm_outcome_writes` re-arms a turn's parked rows as awaiting before that reply is sent.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from tai42_contract.states import OUTCOME_STATUS_KEY

from tai42_skeleton.states import db as states_db

from .drain import live_states_service
from .enqueue import dispatch_pending_save, rearm_parked
from .metrics import outbox_metrics
from .models import OutboxCall, OutboxItem


@contextmanager
def _failure_counted() -> Iterator[None]:
    """Count a failed settle of held rows on ``outcome_release_failures``; the failure is re-raised."""
    try:
        yield
    except Exception:
        outbox_metrics().outcome_release_failures.inc()
        raise


def _with_status(item: OutboxItem, status: str) -> OutboxItem:
    write = item.write
    if write is None:
        raise ValueError("an item held for the reply's outcome carries no write")
    completed = write.model_copy(update={"input": {**write.input, OUTCOME_STATUS_KEY: status}})
    return item.model_copy(update={"write": completed})


def _call_with_status(call: OutboxCall, status: str) -> OutboxCall:
    payload = {**call.payload, "arguments": {**call.payload["arguments"], OUTCOME_STATUS_KEY: status}}
    return call.model_copy(update={"payload": payload})


async def release_outcome_writes(turn_id: str, status: str) -> None:
    """Release ``turn_id``'s held rows, awaiting or parked, with its reply's first announced ``status``; apply them.

    A failed release is counted and raised, the rows still held.
    """
    if not states_db.states_store_configured():
        return
    with _failure_counted():
        service = live_states_service()
        store = service._store
        async with store.begin() as conn:
            released = []
            for row in await store.outbox_lock_held(conn, turn_id):
                records = [_with_status(item, status) for item in row.records]
                calls = [_call_with_status(call, status) for call in row.calls]
                await store.outbox_mark_released(conn, row.id, landed_status=status, records=records, calls=calls)
                released.append((row.id, bool(records), bool(calls)))
    for row_id, has_records, has_calls in released:
        await dispatch_pending_save(service, row_id, has_records=has_records, has_calls=has_calls)


async def finish_outcome_writes_unmade(turn_id: str) -> int:
    """Delete ``turn_id``'s held rows, awaiting or parked, applying and running none; the number deleted, counted.

    A failed delete is counted and raised.
    """
    if not states_db.states_store_configured():
        return 0
    with _failure_counted():
        unmade = await live_states_service()._store.outbox_finish_unmade(turn_id)
    outbox_metrics().outcome_unmade.inc(unmade)
    return unmade


async def park_outcome_writes(turn_id: str | None) -> int:
    """Park ``turn_id``'s awaiting rows, its reply left to a later execution; the number parked.

    No turn parks nothing. A failed park is counted and raised, the rows still awaiting.
    """
    if turn_id is None or not states_db.states_store_configured():
        return 0
    with _failure_counted():
        return await live_states_service()._store.outbox_park(turn_id)


async def rekey_outcome_writes(from_turn: str, to_turn: str, subject_keys: Sequence[str]) -> int:
    """Move ``from_turn``'s held rows to ``to_turn``, parked, widened by ``to_turn``'s ``subject_keys``.

    The number moved. ``to_turn``'s commit or its reply's send re-arms them; its landing settles them.
    A failed move is counted and raised, the rows still held by ``from_turn``.
    """
    if not states_db.states_store_configured():
        return 0
    with _failure_counted():
        return await live_states_service()._store.outbox_rekey(from_turn, to_turn, subject_keys)


async def rearm_outcome_writes(turn_id: str) -> int:
    """Re-arm ``turn_id``'s parked rows as awaiting its reply, in one transaction; the number re-armed.

    A failed re-arm is counted and raised, the rows still parked.
    """
    if not states_db.states_store_configured():
        return 0
    with _failure_counted():
        service = live_states_service()
        async with service._store.begin() as conn:
            return await rearm_parked(service, turn_id, conn)
