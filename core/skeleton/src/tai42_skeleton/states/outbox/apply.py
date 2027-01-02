"""Applying a pending save: its record part exactly once, then its deferred calls, none again once it may have acted.

``apply_row`` applies a row's records in ONE transaction that also removes the row (or moves it to
its calls phase), after taking every record key's advisory lock in sorted order and finding no
older row with unapplied records on those keys (per-key FIFO). ``run_calls`` runs a row's calls
under a leased claim that waits for every older outstanding row on its subjects. A transient failure
of the record part, or of a call whose target had not started, is retried with a backoff, and no
attempt is made before that backoff ends; any other one, or the last attempt, fails the row loudly
and holds its subjects. A row awaiting
its reply's outcome is held until the outcome releases it; a released row applies its writes as
written, under the origin completed at hold.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
import weakref
from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any

from psycopg.errors import LockNotAvailable
from tai42_contract.errors import ErrorKind, error_kind
from tai42_contract.monitoring import TraceContext
from tai42_kit.utils.data.jq_util import current_user_of_record
from tai42_kit.utils.error_text import named_error_text

from tai42_skeleton.states.db import states_settings
from tai42_skeleton.states.service.staging import staged_from_outbox

from .calls import DeferredCallNotStartedError, deferred_call_kind
from .keys import record_key
from .loud import report_failed
from .metrics import outbox_metrics
from .models import OutboxItem, OutboxRow, RowApply

if TYPE_CHECKING:
    from psycopg import AsyncConnection
    from tai42_contract.states.models import ApplyResult, StateBatchWrite

    from tai42_skeleton.states.service.base import _StatesServiceBase
    from tai42_skeleton.states.store.store import PostgresStatesStore

logger = logging.getLogger(__name__)

_TRANSIENT_KINDS = frozenset({ErrorKind.TIMED_OUT, ErrorKind.UNAVAILABLE, ErrorKind.DELIVERY_FAILED})


def is_transient(exc: BaseException) -> bool:
    """Whether a failure may pass on a retry: a timeout, an unavailable dependency, a lost connection."""
    return error_kind(exc) in _TRANSIENT_KINDS


# -- the record part --------------------------------------------------------
async def apply_row(service: _StatesServiceBase, row_id: int, *, deadline: float | None = None) -> RowApply:
    """Apply row ``row_id``'s record part, first applying every older row it is ordered behind.

    ``deadline`` (a ``monotonic()`` instant) bounds every lock wait of a reader's help-along;
    without one the wait is bounded by ``STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS``.
    """
    while True:
        older = await _apply_once(service, row_id, deadline)
        if isinstance(older, RowApply):
            return older
        older_id, older_status = older
        if older_status == "awaiting_outcome":
            return RowApply("awaiting", held_by=older_id)
        if older_status != "pending":
            return RowApply("held", held_by=older_id)
        first = await apply_row(service, older_id, deadline=deadline)
        if first.outcome in ("awaiting", "held"):
            return first
        if first.outcome == "failed":
            return RowApply("held", held_by=older_id)
        if first.outcome in ("retry", "contended"):
            return RowApply(first.outcome, error=first.error, retry_in=first.retry_in)


def _lock_timeout(deadline: float | None) -> float:
    if deadline is None:
        return states_settings().outbox_drain_timeout_seconds
    return max(0.001, deadline - monotonic())


def _applicable_at(row: OutboxRow) -> datetime:
    """When a ``pending`` row became applicable; such a row always carries it."""
    if row.applicable_at is None:
        raise AssertionError(f"pending save {row.id} has no applicable_at")
    return row.applicable_at


def _not_applicable_now(row: OutboxRow, retry_in: float | None) -> RowApply | None:
    """The answer for a row that takes no attempt now; ``None`` for a ``pending`` row that is due."""
    if row.status == "awaiting_outcome":
        return RowApply("awaiting", held_by=row.id)
    if row.status == "failed" and row.records_applied_at is None:
        return RowApply("failed", held_by=row.id)
    if row.status != "pending":
        return RowApply("not_pending")
    if retry_in is not None:
        return RowApply("retry", retry_in=retry_in)
    return None


async def _apply_once(service: _StatesServiceBase, row_id: int, deadline: float | None) -> RowApply | tuple[int, str]:
    """One attempt in one transaction; an older unapplied row on the keys is returned instead."""
    store = service._store
    keys = await store.outbox_record_keys(row_id)
    if keys is None:
        return RowApply("not_pending")
    try:
        async with store.begin() as conn:
            await store.outbox_lock_keys(conn, keys, _lock_timeout(deadline))
            older = await store.outbox_older_unapplied(conn, row_id, keys)
            if older is not None:
                return older
            locked = await store.outbox_lock_row(conn, row_id)
            if locked is None:
                return RowApply("not_pending")
            row, retry_in = locked
            not_now = _not_applicable_now(row, retry_in)
            if not_now is not None:
                return not_now
            applicable_at = _applicable_at(row)
            served: tuple[list[ApplyResult], list[ApplyResult]] | None = None
            if row.landed_status is not None:
                await _apply_released(service, row, conn)
            else:
                writes, records = staged_from_outbox(row.records, row.subjects)
                results = await service._commit_writes(writes, staged=records, conn=conn)
                served = ([r.provisional for r in records], results)
            await store.outbox_finish_records(conn, row_id, has_calls=bool(row.calls))
    except LockNotAvailable as exc:
        outbox_metrics().lock_waits.inc()
        logger.info("states outbox: pending save %s waited past its lock timeout; it stays pending", row_id)
        return RowApply("contended", error=exc)
    except Exception as exc:
        return await _attempt_failed(store, row_id, "records", exc, claim=None)
    metrics = outbox_metrics()
    metrics.applied.labels("records").inc()
    metrics.apply_latency_seconds.observe((datetime.now(UTC) - applicable_at).total_seconds())
    if served is not None:
        _report_divergence(row, *served)
    return RowApply("applied")


async def _apply_released(service: _StatesServiceBase, row: OutboxRow, conn: AsyncConnection[Any]) -> None:
    """Apply a released row's held writes on ``conn``, in record order, each as written.

    Each write runs its program over the committed record under the origin completed when it was
    held, ``$current_user`` reading as it did then; nothing was projected for it, so there is no
    served answer to compare.
    """
    held: list[tuple[StateBatchWrite, str, OutboxItem]] = []
    for item in row.records:
        write = item.write
        if write is None or write.template_jq is None:
            raise ValueError(f"pending save {row.id} holds an item for the reply's outcome that is not a program write")
        held.append((write, write.template_jq, item))
    for write, program, item in sorted(held, key=lambda entry: record_key(entry[0].state, entry[0].subject)):
        with current_user_of_record(item.current_user):
            await service._apply_template_jq_completed(
                write.state,
                write.subject,
                program,
                write.input,
                op_id=write.op_id,
                origin=item.completed_origin,
                conn=conn,
                admit_erasing=True,
            )


def _report_divergence(row: OutboxRow, provisional: list[ApplyResult], applied: list[ApplyResult]) -> None:
    """Log, count and emit where the applied answer differs from the one the run was served."""
    diverged = [
        {"index": i, "field": field, "staged": getattr(staged, field), "applied": getattr(landed, field)}
        for i, (staged, landed) in enumerate(zip(provisional, applied, strict=True))
        for field in ("applied", "skipped")
        if getattr(staged, field) != getattr(landed, field)
    ]
    if not diverged:
        return
    logger.warning("states outbox: pending save %s diverged from its projection: %s", row.id, diverged)
    outbox_metrics().divergences.inc()
    if row.trace_id is None:
        return
    from tai42_skeleton.monitoring import get_monitoring

    get_monitoring().writer.create_event(
        name="state:pending-save-divergence",
        trace_context=TraceContext(trace_id=row.trace_id, parent_span_id=row.parent_span_id),
        output={"outbox_id": str(row.id), "divergences": diverged},
    )


async def _answer_now(store: PostgresStatesStore, row_id: int) -> RowApply:
    """What row ``row_id`` answers as it stands, no attempt made; a due one answers ``retry`` in 0 seconds."""
    current = await store.outbox_row_and_due(row_id)
    if current is None:
        return RowApply("not_pending")
    return _not_applicable_now(*current) or RowApply("retry", retry_in=0.0)


async def _attempt_failed(
    store: PostgresStatesStore,
    row_id: int,
    phase: str,
    exc: BaseException,
    *,
    claim: str | None,
    may_have_acted: bool = False,
) -> RowApply:
    """Record one failed attempt: back off when transient and attempts remain, else fail the row loudly.

    ``may_have_acted`` is whether the attempt may have done something another one would repeat: the row then fails.
    A record-part failure on a row no longer ``pending`` and due is no attempt: the answer is what the row is now.
    """
    transient = is_transient(exc)
    outcome = await store.outbox_record_failure(
        row_id,
        phase=phase,
        error=named_error_text(exc),
        retryable=transient and not may_have_acted,
        max_attempts=states_settings().outbox_max_attempts,
        retry_base_seconds=states_settings().outbox_retry_base_seconds,
        retry_cap_seconds=states_settings().outbox_retry_cap_seconds,
        claim=claim,
    )
    now = RowApply("not_pending")
    if outcome is None and phase == "records":
        now = await _answer_now(store, row_id)
        if now.outcome == "retry":
            logger.warning(
                "states outbox: pending save %s met a failure before it is due, which counts as no attempt: %s",
                row_id,
                named_error_text(exc),
            )
            return replace(now, error=exc)
    metrics = outbox_metrics()
    metrics.attempt_failures.labels(phase, "transient" if transient else "deterministic").inc()
    if outcome is None:
        logger.error(
            "states outbox: pending save %s failed in its %s phase and moved on before the failure was recorded: %s",
            row_id,
            phase,
            named_error_text(exc),
            exc_info=exc,
        )
        return replace(now, error=exc)
    status, attempts, retry_in = outcome
    if status != "failed":
        logger.warning(
            "states outbox: pending save %s failed attempt %d in its %s phase; retrying after a backoff: %s",
            row_id,
            attempts,
            phase,
            named_error_text(exc),
        )
        return RowApply("retry", error=exc, retry_in=retry_in)
    metrics.failed.labels(phase).inc()
    failed = await store.outbox_row(row_id)
    if failed is not None:
        await report_failed(failed, error_kind=error_kind(exc).value)
    return RowApply("failed", held_by=row_id, error=exc)


# -- the scope of a save's calls --------------------------------------------
@dataclass(frozen=True, slots=True)
class _EntryMark:
    """The subjects one task has drained at its run entries.

    The task is held weakly: every snapshot of a context carrying the mark keeps it.
    """

    task: weakref.ref[asyncio.Task[Any]]
    subjects: frozenset[str]


@dataclass(frozen=True, slots=True)
class _ApplyingSave:
    """The pending save whose deferred calls the current execution runs, under one claim."""

    save_id: int
    subject_keys: frozenset[str]
    claim: str


_run_entry_mark: ContextVar[_EntryMark | None] = ContextVar("tai42_states_run_entry_mark", default=None)
# Inherited by every task a deferred call starts; a drain honours it only while the save still runs under the claim.
_applying_save: ContextVar[_ApplyingSave | None] = ContextVar("tai42_states_applying_save", default=None)


@contextmanager
def outbox_apply_scope(save_id: int, subject_keys: frozenset[str], claim: str) -> Iterator[None]:
    """Bind the execution of save ``save_id``'s deferred calls under ``claim``.

    The binding task's own run entries skip the drain of the save's subjects (its claim ordered them); a drain beneath
    it, in any task, skips only the saves whose calls wait on this one.
    """
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("outbox_apply_scope must run inside an asyncio task")
    mark_token = _run_entry_mark.set(_EntryMark(task=weakref.ref(task), subjects=subject_keys))
    save_token = _applying_save.set(_ApplyingSave(save_id=save_id, subject_keys=subject_keys, claim=claim))
    try:
        yield
    finally:
        _applying_save.reset(save_token)
        _run_entry_mark.reset(mark_token)


def current_applying_save() -> _ApplyingSave | None:
    """The deferred-call scope bound to the current execution, or ``None``."""
    return _applying_save.get()


# -- the calls part ---------------------------------------------------------
class DeferredCallCancelledError(Exception):
    """A deferred call raised ``CancelledError`` itself, while nothing cancelled the save's run."""

    __tai_error_kind__ = ErrorKind.CANCELLED

    def __init__(self, target: str) -> None:
        """Name the ``target`` whose call raised."""
        super().__init__(f"deferred call {target!r} raised its own CancelledError; nothing cancelled this save")


class _ClaimLostError(Exception):
    """The calls claim was taken over by another runner."""


class _EndNotRecordedError(Exception):
    """The store failed while a call's end was recorded: whether it was recorded is not known."""


class _NotRunAgainError(Exception):
    """The call a lapsed claim interrupted is not run again: it may have acted. The message is the save's error."""

    def __init__(self, target: str) -> None:
        """Name the ``target`` whose call was interrupted."""
        super().__init__(
            f"deferred call {target!r} was interrupted before its end was recorded: it may have acted, "
            "so it is not run again"
        )


@dataclass(slots=True)
class _RunningCall:
    """The target of the call a claimed row is at, kept by its calls task for whoever records the task's end."""

    target: str


async def run_calls(service: _StatesServiceBase, row_id: int) -> None:
    """Run row ``row_id``'s deferred calls in order under a leased claim, then delete the row.

    No claim (another runner holds it, an older row on its subjects is outstanding, or it is not
    due) is a no-op. A call a lapsed claim interrupted, and one whose target started and then
    failed, fails the row: it may have acted. The end of a claimed call is
    recorded on the row, with three exceptions: a run that is itself cancelled, or whose store
    cannot be reached to record the end, leaves the row claimed until its lease lapses; a run whose
    claim another runner took leaves the row to that runner.
    """
    store = service._store
    me = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
    lease = states_settings().outbox_claim_lease_seconds
    claimed = await store.outbox_claim_calls(row_id, me, lease)
    if claimed is None:
        return
    previous, row = claimed
    await _run_under_claim(store, row, previous, me, lease)


async def _fail_interrupted(store: PostgresStatesStore, row_id: int, error: str, claim: str) -> None:
    """Fail a row whose interrupted call is not run again."""
    if await store.outbox_fail(row_id, phase="calls", error=error, claim=claim):
        outbox_metrics().failed.labels("calls").inc()
        failed = await store.outbox_row(row_id)
        if failed is not None:
            await report_failed(failed, error_kind=None)


async def _run_under_claim(store: PostgresStatesStore, row: OutboxRow, previous: str, claim: str, lease: float) -> None:
    """Run the calls in their own task while a heartbeat holds the claim, and record how they ended.

    A lost claim cancels them. ``previous`` is the status the claim replaced.
    """
    at = _RunningCall(row.calls[-1].target)
    calls = asyncio.create_task(_run_claimed(store, row, previous, claim, at), name=f"tai-states-outbox-calls-{row.id}")
    lost = asyncio.Event()
    heartbeat = asyncio.create_task(_heartbeat(store, row.id, claim, lease, calls, lost))
    try:
        await calls
    except asyncio.CancelledError as exc:
        task = asyncio.current_task()
        if task is not None and task.cancelling() > 0:
            raise
        if lost.is_set():
            logger.exception("states outbox: pending save %s lost its calls claim; its call was cancelled", row.id)
            return
        own = DeferredCallCancelledError(at.target)
        own.__cause__ = exc
        await _attempt_failed(store, row.id, "calls", own, claim=claim, may_have_acted=True)
    except _NotRunAgainError as exc:
        await _fail_interrupted(store, row.id, str(exc), claim)
    except _EndNotRecordedError:
        logger.exception(
            "states outbox: the end of a deferred call of pending save %s could not be recorded; the save stays "
            "claimed until its lease lapses",
            row.id,
        )
    except _ClaimLostError:
        logger.exception("states outbox: pending save %s lost its calls claim to another runner", row.id)
    except DeferredCallNotStartedError as exc:
        await _attempt_failed(store, row.id, "calls", exc.failure, claim=claim)
    except Exception as exc:
        await _attempt_failed(store, row.id, "calls", exc, claim=claim, may_have_acted=True)
    finally:
        heartbeat.cancel()
        if not calls.done():
            calls.cancel()


async def _run_claimed(store: PostgresStatesStore, row: OutboxRow, previous: str, claim: str, at: _RunningCall) -> None:
    """Run the claimed row's remaining calls in order, ``at`` naming the current one, then delete the row."""
    subject_keys = frozenset(row.subject_keys)
    for index in range(row.calls_done, len(row.calls)):
        call = row.calls[index]
        at.target = call.target
        kind = deferred_call_kind(call.kind)
        if previous == "running" and index == row.calls_done:
            raise _NotRunAgainError(call.target)
        with outbox_apply_scope(row.id, subject_keys, claim):
            await kind.apply(call.payload, idempotency_key=f"{row.id}:{index}")
        await _record_end(store.outbox_call_done(row.id, claim))
    await _record_end(store.outbox_delete_claimed(row.id, claim))
    outbox_metrics().applied.labels("calls").inc()


async def _record_end(recording: Awaitable[bool]) -> None:
    """Await a write that records what a claimed row's calls have done; it holds only while the claim does."""
    try:
        held = await recording
    except Exception as exc:
        raise _EndNotRecordedError from exc
    if not held:
        raise _ClaimLostError


async def _heartbeat(
    store: PostgresStatesStore,
    row_id: int,
    claim: str,
    lease: float,
    calls: asyncio.Task[None],
    lost: asyncio.Event,
) -> None:
    """Extend the claim's lease every third of it; a lost claim cancels the calls.

    A beat that fails leaves the claim to the next one: past the lease, that one finds it lost if
    another runner took it.
    """
    while not calls.done():
        await asyncio.sleep(lease / 3)
        if calls.done():
            return
        try:
            held = await store.outbox_heartbeat(row_id, claim, lease)
        except Exception:
            logger.warning(
                "states outbox: pending save %s: its calls claim could not be renewed; trying again",
                row_id,
                exc_info=True,
            )
            continue
        if not held:
            lost.set()
            calls.cancel()
            return


# -- the fast path ----------------------------------------------------------
async def apply_and_call(service: _StatesServiceBase, row_id: int, *, has_calls: bool) -> None:
    """The fast path's root task: apply the record part, then run the calls in this task."""
    try:
        await apply_row(service, row_id)
        if has_calls:
            await run_calls(service, row_id)
    except Exception:
        logger.exception("states outbox: pending save %s failed on the fast path; the sweep retries it", row_id)
