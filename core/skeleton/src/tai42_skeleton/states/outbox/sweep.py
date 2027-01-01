"""The per-process recovery sweep of pending saves.

Every ``STATES_OUTBOX_SWEEP_SECONDS`` a pass applies the due ``pending`` rows, starts a calls round and
sets the gauges. The round runs the calls of the due ``calls`` rows and of the ``running`` rows whose
claim lapsed, one row after another, in a root task of its own: a config reload ends the sweep of the
retired generation and leaves the round running, and one round runs at a time in the process. Every
process that runs the app lifespan runs a sweep; the advisory locks and the calls claim make
concurrent sweeps safe, so any process recovers any row.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from time import monotonic

from tai42_skeleton.states import db as states_db
from tai42_skeleton.states.db import states_settings
from tai42_skeleton.utils.tasks import cancel_and_wait

from .apply import apply_row, run_calls
from .drain import live_states_service
from .metrics import outbox_metrics
from .models import ROW_STATUSES
from .tasks import in_flight_tasks, spawn_tracked

logger = logging.getLogger(__name__)

_BATCH = 100

_sweep_task: asyncio.Task[None] | None = None
_calls_round: asyncio.Task[None] | None = None

# Set by the shutdown stop: the calls round then claims no further row.
_stopping = False


async def sweep_pass() -> None:
    """One recovery pass over the outbox."""
    service = live_states_service()
    store = service._store
    for row_id in await store.outbox_due_pending(_BATCH):
        await apply_row(service, row_id)
    _start_calls_round()
    counts: dict[str, tuple[int, datetime | None]] = dict.fromkeys(ROW_STATUSES, (0, None))
    for status, rows, oldest in await store.outbox_status_counts():
        counts[status] = (rows, oldest)
    metrics = outbox_metrics()
    for status, (rows, _oldest) in counts.items():
        metrics.rows.labels(status).set(rows)
    oldest = [o for _rows, o in counts.values() if o is not None]
    metrics.oldest_age_seconds.set((datetime.now(UTC) - min(oldest)).total_seconds() if oldest else 0.0)


def _start_calls_round() -> None:
    """Start a calls round, unless one is still running in this process."""
    global _calls_round
    if _calls_round is None or _calls_round.done():
        _calls_round = spawn_tracked(_run_due_calls(), name="tai-states-outbox-calls-round")


async def _run_due_calls() -> None:
    """Run the calls of every due row, oldest first; a raise ends the round, logged and counted.

    The live service is read for each row, so a round that outlives a config reload goes on under the
    current generation.
    """
    try:
        for row_id in await live_states_service()._store.outbox_due_calls(_BATCH):
            if _stopping:
                return
            await run_calls(live_states_service(), row_id)
    except Exception:
        outbox_metrics().sweep_errors.inc()
        logger.exception("states outbox: a calls round failed; the next sweep pass starts another")


async def _sweep_loop(interval: float) -> None:
    """Run a pass every ``interval`` seconds for the life of the generation; a failing pass is logged and counted."""
    while True:
        await asyncio.sleep(interval)
        try:
            await sweep_pass()
        except Exception:
            outbox_metrics().sweep_errors.inc()
            logger.error("states outbox: sweep pass failed; retrying in %ss", interval, exc_info=True)


def _on_sweep_done(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("states outbox: the sweep task died unexpectedly", exc_info=exc)


def start_state_outbox_sweep() -> None:
    """(Re)start the sweep on the serving loop and register its cancel with the current epoch.

    Reads the outbox settings, so a bad setting pair fails the boot loudly. Clears the stopping flag,
    so a lifespan that starts again runs calls again. A no-op while the states feature is off.
    """
    global _stopping, _sweep_task
    if not states_db.states_store_configured():
        return
    _stopping = False
    interval = states_settings().outbox_sweep_seconds
    previous = _sweep_task
    if previous is not None and not previous.done():
        previous.cancel()
    logger.info("states outbox: sweeping pending saves every %ss", interval)
    task = asyncio.create_task(_sweep_loop(interval), name="tai-states-outbox-sweep")
    task.add_done_callback(_on_sweep_done)
    _sweep_task = task
    from tai42_skeleton.app.epoch import current_epoch_or_none

    epoch = current_epoch_or_none()
    if epoch is None:
        return

    async def _cancel() -> None:
        if task.done():
            return
        await cancel_and_wait(task)

    epoch.register_periodic_loop(_cancel)


def shutdown_drain_seconds() -> float:
    """The bound of a healthy :func:`stop_state_outbox_sweep`: the in-flight applies' shutdown grace."""
    return states_settings().outbox_shutdown_grace_seconds


async def stop_state_outbox_sweep() -> None:
    """Cancel the sweep, give the tasks in flight, those started meanwhile included, the grace, then cancel the rest.

    From the moment it begins the calls round claims no further row; its call in progress has the grace.
    What is cancelled is named.
    """
    global _stopping, _sweep_task
    _stopping = True
    task = _sweep_task
    _sweep_task = None
    if task is not None and not task.done():
        await cancel_and_wait(task)
    grace = shutdown_drain_seconds()
    deadline = monotonic() + grace
    # A task in flight may start another, so what is tracked is read again after each wait.
    while still := in_flight_tasks():
        left = deadline - monotonic()
        if left <= 0:
            break
        await asyncio.wait(still, timeout=left)
    if not still:
        return
    for task in still:
        task.cancel()
    await asyncio.gather(*still, return_exceptions=True)
    logger.warning(
        "states outbox: shutdown cancelled %d in-flight pending-save task(s) after %ss: %s",
        len(still),
        grace,
        sorted(t.get_name() for t in still),
    )
