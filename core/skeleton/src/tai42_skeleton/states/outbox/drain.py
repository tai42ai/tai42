"""The drains: a subject's outstanding pending saves are finished before anything reads or runs on it.

Read side: a record read or write that meets an unapplied save on its subject applies it first
(help-along) and runs again; a failed save raises :class:`StatePendingSaveFailedError`, never a
timeout. A save awaiting its reply's outcome is waited for until the outcome releases it, and one in
its backoff until it is due, bounded by the drain's deadline. The whole-state scans raise on, skip or
count the held saves, and an erase drains the subjects it clears. Run side: every run entry waits
for the outstanding saves of its door's candidate subjects — their records AND their deferred calls —
unless the same task already drained them; inside a deferred call a drain skips exactly the saves
whose calls wait on that call's save.
"""

from __future__ import annotations

import asyncio
import json
import logging
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

from tai42_contract.states.errors import StatePendingSaveFailedError, StatePendingSaveTimeoutError
from tai42_contract.states.models import StateSubject
from tai42_contract.states.pending import HeldPendingSave

from tai42_skeleton.states import db as states_db
from tai42_skeleton.states.context import current_state_context
from tai42_skeleton.states.db import states_settings

from .apply import apply_row
from .keys import subject_key_of, subject_keys_of
from .metrics import outbox_metrics
from .models import OutboxPending, OutboxRow, RowApply
from .target_lines import save_under_target_line

if TYPE_CHECKING:
    from tai42_skeleton.states.service.base import _StatesServiceBase

logger = logging.getLogger(__name__)

HeldMode = Literal["raise", "skip", "count"]


def _drain_timeout() -> float:
    return states_settings().outbox_drain_timeout_seconds


def describe_key(key: str) -> str:
    """A record or subject key as an operator reads it: ``tk/tn/kind/key`` (``of state 's'`` for a record)."""
    parts = json.loads(key)
    if len(parts) == 5:
        state, tk, tn, kind, subject = parts
        return f"{tk}/{tn}/{kind}/{subject} of state {state!r}"
    return "/".join(parts)


def _failed(key: str, save_id: int) -> StatePendingSaveFailedError:
    return StatePendingSaveFailedError(
        f"subject {describe_key(key)} has a failed pending save {save_id}; an operator must retry or discard it",
        save_id=str(save_id),
    )


def _held_behind(key: str, save_id: int, held_by: int) -> StatePendingSaveFailedError:
    return StatePendingSaveFailedError(
        f"subject {describe_key(key)} has pending save {save_id} held behind failed pending save {held_by}; "
        f"an operator must retry or discard {held_by}",
        save_id=str(held_by),
    )


def _timed_out(key: str, save_id: int) -> StatePendingSaveTimeoutError:
    return StatePendingSaveTimeoutError(
        f"subject {describe_key(key)} still has pending save {save_id} after {_drain_timeout()}s",
        save_id=str(save_id),
    )


def _holder(outcome: RowApply) -> int:
    if outcome.held_by is None:
        raise AssertionError("a held or awaiting apply names the save that holds it")
    return outcome.held_by


def _raise_unfinished(key: str, row_id: int, outcome: RowApply) -> None:
    """Raise what a reader reads when its help-along could not apply row ``row_id``."""
    if outcome.outcome == "awaiting":
        raise _timed_out(key, _holder(outcome))
    if outcome.outcome == "held":
        raise _held_behind(key, row_id, _holder(outcome))
    if outcome.outcome == "failed":
        raise _failed(key, row_id) from outcome.error
    if outcome.outcome in ("contended", "retry"):
        raise _timed_out(key, row_id) from outcome.error


async def _released(service: _StatesServiceBase, row_id: int, deadline: float) -> bool:
    """Wait until row ``row_id`` no longer awaits its reply's outcome; ``False`` when the deadline passes first."""
    while True:
        status = await service._store.outbox_status(row_id)
        if status is None or status[0] != "awaiting_outcome":
            return True
        if monotonic() >= deadline:
            return False
        await asyncio.sleep(states_settings().outbox_drain_poll_seconds)


async def _due(outcome: RowApply, deadline: float) -> bool:
    """Wait out the backoff of a ``retry`` answer, or until the deadline; ``False`` when it has already passed."""
    if outcome.retry_in is None:
        raise AssertionError("a retry apply says when the save is due")
    left = deadline - monotonic()
    if left <= 0:
        return False
    await asyncio.sleep(min(outcome.retry_in, left))
    return True


async def _apply_when_due(service: _StatesServiceBase, row_id: int, deadline: float) -> RowApply:
    """Apply row ``row_id``'s records, waiting out what holds it: a reply's outcome awaited, or a backoff.

    An ``awaiting`` or a ``retry`` answer comes back only once the deadline has passed.
    """
    while True:
        outcome = await apply_row(service, row_id, deadline=deadline)
        if outcome.outcome == "awaiting":
            waited = await _released(service, _holder(outcome), deadline)
        elif outcome.outcome == "retry":
            waited = await _due(outcome, deadline)
        else:
            return outcome
        if not waited:
            return outcome


def _measure_wait(door: Literal["read", "run_entry"], started: float) -> None:
    """Count one drain's wait at ``door`` and how long it took, whether the wait ended well or raised."""
    metrics = outbox_metrics()
    metrics.drain_waits.labels(door).inc()
    metrics.drain_wait_seconds.labels(door).observe(monotonic() - started)


# -- the read side ----------------------------------------------------------
async def drained[T](service: _StatesServiceBase, call: Callable[[], Awaitable[T]]) -> T:
    """Run ``call``; while it meets an unapplied pending save, drain it and run ``call`` again.

    Bounded by one ``STATES_OUTBOX_DRAIN_TIMEOUT_SECONDS`` deadline. ``call`` must raise
    :class:`OutboxPending` before it writes anything, so running it again repeats nothing.
    """
    started: float | None = None
    deadline = 0.0
    try:
        while True:
            try:
                return await call()
            except OutboxPending as pending:
                if started is None:
                    started = monotonic()
                    deadline = started + _drain_timeout()
                elif monotonic() >= deadline:
                    rows = await service._store.outbox_unapplied_on_records(pending.keys)
                    if rows:
                        raise _timed_out(pending.keys[0], rows[0][0]) from None
                await drain_records(service, pending.keys, deadline)
    finally:
        if started is not None:
            _measure_wait("read", started)


async def drain_records(service: _StatesServiceBase, keys: Sequence[str], deadline: float) -> None:
    """Apply every row with unapplied records on ``keys``, in id order; a held or failed one raises."""
    key = keys[0]
    for row_id, status in await service._store.outbox_unapplied_on_records(keys):
        if status == "failed":
            raise _failed(key, row_id)
        await _help_along(service, row_id, key, deadline)


def _held_save(row: OutboxRow, state: str, held_by: int) -> HeldPendingSave:
    return HeldPendingSave(
        save_id=str(row.id),
        held_by=str(held_by),
        subjects=[subject for written, subject in row.written_subjects() if written == state],
    )


async def drain_state(
    service: _StatesServiceBase, state: str, deadline: float, *, held: HeldMode, scan: str
) -> list[HeldPendingSave]:
    """Apply every row with unapplied records writing ``state``; meet each held save per ``held``.

    A save awaiting its reply's outcome, or held behind one, is waited for until the deadline and
    is held past it. ``raise`` raises on the first held save naming the save that holds it;
    ``skip`` collects them and logs a WARNING naming them (the scan proceeds over committed
    records); ``count`` collects them for the caller. A row that fails while the scan
    runs, by its help-along or by another runner, is collected as held by itself.
    """
    out: list[HeldPendingSave] = []
    for row in await service._store.outbox_unapplied_on_state(state):
        key = row.record_keys[0]
        held_by: int
        if row.status == "failed":
            held_by = row.id
        else:
            outcome = await _apply_when_due(service, row.id, deadline)
            if outcome.outcome in ("applied", "not_pending"):
                continue
            if outcome.outcome in ("contended", "retry"):
                raise _timed_out(key, row.id) from outcome.error
            if outcome.outcome == "awaiting" and held == "raise":
                raise _timed_out(key, _holder(outcome))
            held_by = outcome.held_by if outcome.held_by is not None else row.id
        if held == "raise":
            if held_by == row.id:
                raise _failed(key, row.id)
            raise _held_behind(key, row.id, held_by)
        out.append(_held_save(row, state, held_by))
    if held == "skip" and out:
        subjects = held_subjects(out)
        logger.warning(
            "states: %s on state %r skipped %d subject(s) held by pending save(s) %s: %s",
            scan,
            state,
            len(subjects),
            sorted({h.held_by for h in out}),
            subjects,
        )
    return out


def held_subjects(held: Sequence[HeldPendingSave]) -> list[dict[str, Any]]:
    """The distinct subjects of ``held``, in first-seen order, as plain dicts for a log line."""
    seen: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for save in held:
        for subject in save.subjects:
            seen.setdefault((subject.target_kind, subject.target_name, subject.kind, subject.key), subject.model_dump())
    return list(seen.values())


# -- the run side -----------------------------------------------------------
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


def _states_on() -> bool:
    """Whether the states feature is on, read through its module at call time."""
    return states_db.states_store_configured()


@asynccontextmanager
async def run_entry_drain() -> AsyncIterator[None]:
    """Wait for the ambient subject's outstanding saves at a run entry, unless THIS task already drained them.

    A mark set by another task (a ``create_task``/``gather`` child inherits a copy of it) never skips a drain.
    """
    ctx = current_state_context()
    keys = frozenset(subject_keys_of(ctx.addressed_subjects())) if ctx is not None and _states_on() else frozenset()
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("run_entry_drain must run inside an asyncio task")
    mark = _run_entry_mark.get()
    drained_keys = mark.subjects if mark is not None and mark.task() is task else frozenset()
    missing = keys - drained_keys
    if missing:
        await drain_subjects(
            live_states_service(), missing, deadline=monotonic() + _drain_timeout(), applying=_applying_save.get()
        )
    token = _run_entry_mark.set(_EntryMark(task=weakref.ref(task), subjects=drained_keys | keys))
    try:
        yield
    finally:
        _run_entry_mark.reset(token)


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


def live_states_service() -> _StatesServiceBase:
    """The live app's states service; the outbox's sweep, run entries and referees reach it here."""
    from tai42_skeleton.app.instance import built_app

    app = built_app()
    if app is None:
        raise RuntimeError("the states outbox runs inside the app; no app is built")
    return app._states_service


async def _live_scope(service: _StatesServiceBase, applying: _ApplyingSave | None) -> _ApplyingSave | None:
    """The scope while its save still runs its calls under its claim; a lapsed one is dropped."""
    if applying is None:
        return None
    status = await service._store.outbox_status(applying.save_id)
    if status is None or status[0] != "running" or status[1] != applying.claim:
        return None
    return applying


def _waits_on(applying: _ApplyingSave, row_id: int, row_keys: Sequence[str]) -> bool:
    """Whether a row's calls wait directly on the applying save (newer, sharing a subject)."""
    return row_id > applying.save_id and not applying.subject_keys.isdisjoint(row_keys)


async def drain_subjects(
    service: _StatesServiceBase,
    keys: frozenset[str] | Sequence[str],
    deadline: float,
    *,
    applying: _ApplyingSave | None = None,
) -> None:
    """Finish every outstanding save on the subject ``keys`` — records and deferred calls — in id order.

    A failed save, or one held behind a failed save, raises at once; only a save still working can
    time out. ``applying`` (inside a deferred call) skips its own save and the saves whose calls
    wait on it, while its save still runs under its claim.
    """
    applying = await _live_scope(service, applying)
    rows = await service._store.outbox_outstanding_on_subjects(sorted(keys))
    if not rows:
        return
    started = monotonic()
    try:
        for row_id, status, row_keys in rows:
            if applying is not None and row_id == applying.save_id:
                continue
            key = next((k for k in row_keys if k in keys), next(iter(keys)))
            await _finish_row(service, row_id, status, row_keys, key, deadline, applying)
    finally:
        _measure_wait("run_entry", started)


async def _finish_row(
    service: _StatesServiceBase,
    row_id: int,
    status: str,
    row_keys: Sequence[str],
    key: str,
    deadline: float,
    applying: _ApplyingSave | None,
) -> None:
    """Wait for one outstanding row: apply its records, then wait for its calls.

    A row that parked while the wait ran is no longer outstanding: nothing waits on it.
    """
    if status == "failed":
        raise _failed(key, row_id)
    if status in ("pending", "awaiting_outcome"):
        await _help_along(service, row_id, key, deadline)
        now = await service._store.outbox_status(row_id)
        if now is None or now[0] == "parked":
            return
        if now[0] == "failed":
            raise _failed(key, row_id)
    await _wait_calls(service, row_id, row_keys, key, deadline, applying)


async def _wait_calls(
    service: _StatesServiceBase,
    row_id: int,
    row_keys: Sequence[str],
    key: str,
    deadline: float,
    applying: _ApplyingSave | None,
) -> bool:
    """Wait until row ``row_id``'s calls finish; ``True`` when its chain waits on the applying save (skipped).

    The row's calls run only once no older outstanding row shares one of its subjects; each such
    blocker is applied (pending, or once released when awaiting its reply's outcome), waited for
    (calls), or raised on (failed), down the chain.
    """
    while True:
        if applying is not None and _waits_on(applying, row_id, row_keys):
            return True
        blocker = await service._store.outbox_blocker(row_id, row_keys)
        if blocker is None:
            if await _poll_unblocked(service, row_id, key, deadline):
                return False
            continue
        blocker_id, blocker_status, blocker_keys = blocker
        if (
            applying is not None
            and blocker_status != "failed"
            and (blocker_id == applying.save_id or _waits_on(applying, blocker_id, blocker_keys))
        ):
            return True
        if blocker_status == "failed":
            raise _failed(key, blocker_id)
        if blocker_status in ("pending", "awaiting_outcome"):
            await _help_along(service, blocker_id, key, deadline)
            continue
        if await _wait_calls(service, blocker_id, blocker_keys, key, deadline, applying):
            return True


async def _help_along(service: _StatesServiceBase, row_id: int, key: str, deadline: float) -> None:
    """Apply row ``row_id``'s records for a waiting reader; what cannot be applied raises."""
    outcome = await _apply_when_due(service, row_id, deadline)
    if outcome.outcome not in ("applied", "not_pending"):
        _raise_unfinished(key, row_id, outcome)


async def _poll_unblocked(service: _StatesServiceBase, row_id: int, key: str, deadline: float) -> bool:
    """One look at a row nothing older blocks: ``True`` once it is gone; raises when failed or past the deadline."""
    status = await service._store.outbox_status(row_id)
    if status is None:
        return True
    if status[0] == "failed":
        raise _failed(key, row_id)
    if status[0] == "pending":
        await _help_along(service, row_id, key, deadline)
        return False
    if monotonic() >= deadline:
        raise _timed_out(key, row_id)
    await asyncio.sleep(states_settings().outbox_drain_poll_seconds)
    return False


async def drain_for_erase(
    service: _StatesServiceBase,
    target_kind: str,
    target_name: str,
    subjects: Sequence[tuple[str, str]],
    deadline: float,
) -> list[str]:
    """Finish every save not yet finished on the ``(kind, key)`` subjects an erase under one target clears.

    The lines naming those that cannot finish. The subjects reach as far as the erase does: each
    one, and every subject the store's ``subjects_cleared_with`` names as cleared with it. A
    pending save is applied, once released when it or a save it is held behind awaits its reply's
    outcome; a failed one, or one held behind a failed one, is named; a save still awaiting its
    outcome or running its deferred calls is waited for until the deadline, then named. A parked
    save waits on a later execution of its turn, so it is not waited for: each save parked,
    awaiting its outcome or failed when the wait ends is named, one put back under a new id included. Inside
    a deferred call, a save whose records are applied and whose calls wait on that call is neither
    waited for nor named. A save on no cleared subject holds nothing up.
    """
    applying = await _live_scope(service, _applying_save.get())
    keys: set[str] = set()
    for kind, key in subjects:
        named = StateSubject.model_validate(
            {"target_kind": target_kind, "target_name": target_name, "kind": kind, "key": key}
        )
        keys.update(subject_key_of(cleared) for cleared in await service._store.subjects_cleared_with(named))
    where = f"target {target_kind}/{target_name}"
    rows = await service._store.outbox_outstanding_or_parked_on_subjects(sorted(keys))
    if not rows:
        return []
    # Keyed by the save named, so a failed save and the saves held behind it name the same holder once.
    unfinished_saves: dict[int, str] = {}
    for row_id, status, row_keys in rows:
        if status == "parked" or (applying is not None and row_id == applying.save_id):
            continue
        key = next(k for k in row_keys if k in keys)
        unfinished = await _finish_under_target(service, row_id, status, row_keys, key, deadline, applying)
        if unfinished is not None:
            held_by, held_status = unfinished
            unfinished_saves[held_by] = held_status
    after = await service._store.outbox_outstanding_or_parked_on_subjects(sorted(keys))
    unfinished_saves.update(
        (row_id, status) for row_id, status, _keys in after if status in ("parked", "awaiting_outcome", "failed")
    )
    return [save_under_target_line(row_id, status, where) for row_id, status in unfinished_saves.items()]


async def _finish_under_target(
    service: _StatesServiceBase,
    row_id: int,
    status: str,
    row_keys: Sequence[str],
    key: str,
    deadline: float,
    applying: _ApplyingSave | None,
) -> tuple[int, str] | None:
    """Finish one save an erase meets; the save to name, and its status, when it cannot finish by the deadline."""
    store = service._store
    current: str | None = status
    if current in ("pending", "awaiting_outcome"):
        outcome = await _apply_when_due(service, row_id, deadline)
        if outcome.outcome == "awaiting":
            return _holder(outcome), "awaiting_outcome"
        if outcome.outcome == "held":
            return _holder(outcome), "failed"
        if outcome.outcome == "failed":
            return row_id, "failed"
        if outcome.outcome in ("contended", "retry"):
            raise _timed_out(key, row_id)
        now = await store.outbox_status(row_id)
        current = None if now is None else now[0]
    while current in ("calls", "running"):
        if applying is not None and await _calls_wait_on(service, applying, row_id, row_keys):
            return None
        if monotonic() >= deadline:
            return row_id, current
        await asyncio.sleep(states_settings().outbox_drain_poll_seconds)
        now = await store.outbox_status(row_id)
        current = None if now is None else now[0]
    return (row_id, current) if current == "failed" else None


async def _calls_wait_on(
    service: _StatesServiceBase, applying: _ApplyingSave, row_id: int, row_keys: Sequence[str]
) -> bool:
    """Whether the calls of row ``row_id`` can only run after the applying save's, directly or down the chain."""
    while not _waits_on(applying, row_id, row_keys):
        blocker = await service._store.outbox_blocker(row_id, row_keys)
        if blocker is None or blocker[1] == "failed":
            return False
        row_id, _status, row_keys = blocker
        if row_id == applying.save_id:
            return True
    return True
