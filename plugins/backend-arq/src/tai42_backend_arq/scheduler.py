"""Redis-hash scheduler for recurring tool runs.

Each schedule lives in one hash (``arq:schedule:{name}``) holding its target,
args/kwargs, schedule dict, compact ``cron_or_interval`` form, paused flag, and
runtime state (pending job id, last scheduled timestamp, the id of the last run it
started, abort marker). The self-rescheduling ``task_scheduler`` enqueues the target
when due and defers its own replacement; it never waits inside a job, so it holds no
worker slot while a run goes on. Every state change runs under the per-schedule
``schedule_lock`` so deletes, transitions, and flag writes serialize.
``recover_stalled_schedules`` restarts schedules whose pending job is lost, and so does
``resume_schedule``.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import meteorjson
from arq.constants import job_key_prefix
from arq.jobs import Job, JobStatus
from croniter import croniter

from tai42_backend_arq import pool
from tai42_backend_arq.jobs import job_handle
from tai42_backend_arq.records import next_run_after, parse_cron_or_interval, read_stored_paused
from tai42_backend_arq.schedule_hashes import read_schedule_hashes
from tai42_backend_arq.settings import TaskFailedError, arq_settings

logger = logging.getLogger(__name__)


async def wait_job_result(job: Job, timeout: float | None = None) -> Any:
    """``Job.result``, but a replayed stored abort surfaces as ``TaskFailedError``.

    Rather than a raw ``CancelledError`` (which would read as a cancellation of the
    caller). A genuine cancellation of the CALLING task re-raises as-is.
    """
    try:
        return await job.result(timeout=timeout)
    except asyncio.CancelledError as exc:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise TaskFailedError("CancelledError", str(exc) or repr(exc), None) from exc


async def abort_job(job: Job, timeout: float) -> bool:
    """``Job.abort``, but a cancellation of the CALLING task re-raises.

    Instead of being swallowed as the job's confirmed-abort verdict.
    """
    aborted = await job.abort(timeout=timeout)
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError
    return aborted


async def request_job_abort(job: Job) -> bool:
    """Request cancellation of ``job`` without blocking on fleet liveness.

    Returns ``True`` when the job is guaranteed not to run (cancellation
    confirmed, or the job already finished/vanished — a finished job's
    ``Job.abort`` replays its stored outcome, translated back to ``True`` via a
    status re-check). Returns ``False`` when the request is recorded but
    confirmation is still pending (the worker cancels at pick-up). Every other
    failure (connection errors, undecodable payloads) propagates.
    """
    status = await job.status()
    if status in (JobStatus.not_found, JobStatus.complete):
        return True
    try:
        if await abort_job(job, timeout=0):
            return True
    except TimeoutError:
        logger.info("abort of job %s requested; cancellation will be confirmed by the worker", job.job_id)
        return False
    except Exception:
        if await job.status() in (JobStatus.not_found, JobStatus.complete):
            # Finished/vanished during the abort poll: guaranteed not to run.
            return True
        raise
    if await job.status() in (JobStatus.not_found, JobStatus.complete):
        # abort returned False on a replayed success / no retained result:
        # finished or gone, guaranteed not to run.
        return True
    logger.info("abort of job %s requested; cancellation will be confirmed by the worker", job.job_id)
    return False


# The full durable definition stored in a schedule hash. A transition may create
# a missing hash only when it writes all of these fields at once.
_SCHEDULE_DEFINITION_FIELDS = frozenset({"target", "args", "kwargs", "schedule", "cron_or_interval", "paused"})


def schedule_lock(redis: Any, schedule_name: str) -> Any:
    """The per-schedule mutation lock.

    Every state change (transition, flag write, delete) acquires it, so an
    existence check made under it stays true for the write that follows.
    """
    return redis.lock(arq_settings().arq_schedule_lock_key(schedule_name), timeout=5, blocking_timeout=20)


def _pending_due_ts(data: dict[bytes, bytes]) -> float:
    """The due time of the pending job a schedule hash names, ``0.0`` where it holds no readable one."""
    try:
        return float(data.get(b"last_scheduled_ts", b"0"))
    except ValueError:
        return 0.0


async def safe_schedule_transition(
    redis: Any,
    schedule_name: str,
    defer_by: float,
    last_scheduled_ts: float,
    mapping_updates: dict[str, Any] | None = None,
    proceed_if: Callable[[str], Awaitable[bool]] | None = None,
    held: bool = False,
) -> Any:
    """Atomically replace a schedule's pending job and update its hash.

    ``proceed_if`` makes the transition conditional: it is asked, under the lock, about the
    job id the hash names then (``""``: none); while it holds, that job is replaced without an
    abort, else the transition is skipped and returns ``None``. Without it, any pending job is
    aborted before its replacement is enqueued. A
    transition never resurrects a deleted schedule — a gone hash without a full
    definition in ``mapping_updates`` is skipped and returns ``None``. ``held`` is
    :func:`task_scheduler`'s.
    """
    settings = arq_settings()
    key = settings.arq_schedule_key(schedule_name)

    async with schedule_lock(redis, schedule_name):
        current_data = await redis.hgetall(key)
        current_job_id = current_data.get(b"job_id", b"").decode()

        if not current_data and not (mapping_updates and _SCHEDULE_DEFINITION_FIELDS.issubset(mapping_updates)):
            logger.info("Schedule '%s' transition skipped: schedule was deleted.", schedule_name)
            return None

        if proceed_if is not None and not await proceed_if(current_job_id):
            logger.info("Schedule '%s' transition skipped: its condition no longer holds.", schedule_name)
            return None

        if proceed_if is None and current_job_id:
            # Abort the job being replaced first; a failed abort propagates
            # rather than leave the old job live alongside its replacement.
            await request_job_abort(await job_handle(redis, current_job_id))

        return await _enqueue_pending_job(redis, schedule_name, defer_by, last_scheduled_ts, mapping_updates, held=held)


async def _enqueue_pending_job(
    redis: Any,
    schedule_name: str,
    defer_by: float,
    last_scheduled_ts: float,
    mapping_updates: dict[str, Any] | None = None,
    *,
    held: bool = False,
) -> Any:
    """Name a new pending job in the schedule's hash, with ``mapping_updates``, and enqueue it.

    The caller holds the schedule's lock. A run already past is due at once: arq keeps a job no longer than
    a day after its due time, and refuses one older. The queued run ends a recorded recovery failure.
    """
    next_job_id = uuid.uuid4().hex
    # Name the replacement id in the hash BEFORE enqueueing the job under it,
    # so a worker never picks it up while the hash still points at its
    # predecessor. A failure between the two writes leaves a not-found job, which
    # the startup watchdog and a resume replace.
    await redis.hset(
        arq_settings().arq_schedule_key(schedule_name),
        mapping={"job_id": next_job_id, "last_scheduled_ts": str(last_scheduled_ts), **(mapping_updates or {})},
    )
    next_job = await redis.enqueue_job(
        task_scheduler.__qualname__,
        schedule_name,
        held=held,
        _job_id=next_job_id,
        _defer_by=max(defer_by, 0.0),
        _queue_name=arq_settings().queue_name,
    )
    if next_job is None:
        # arq answers a connection lost during its write as it answers an id already taken.
        raise RuntimeError(
            f"Schedule '{schedule_name}': arq did not confirm that its next run (job {next_job_id}) was queued"
        )
    await _clear_recovery_error(redis, schedule_name)
    return next_job


async def _clear_recovery_error(redis: Any, schedule_name: str) -> None:
    """Drop the watchdog's recorded failure of a schedule that has a live job."""
    await redis.hdel(arq_settings().arq_schedule_key(schedule_name), "recovery_error", "recovery_failed_at")


async def abort_schedule_task(key: str) -> None:
    """Abort the pending job of the schedule hash at ``key``.

    The ``aborted`` marker is set to the job id first, so even a job whose
    cancellation is never processed exits without effect. Failures propagate.
    """
    async with pool.arq_connection() as arq_redis:
        if await arq_redis.exists(key):
            data = await arq_redis.hgetall(key)
            prev_job_id = data.get(b"job_id", b"").decode()
            if prev_job_id:
                await arq_redis.hset(key, "aborted", prev_job_id)
                await request_job_abort(await job_handle(arq_redis, prev_job_id))


async def _still_names(job_id: str, current_job_id: str) -> bool:
    """Whether the hash still names ``job_id``."""
    return current_job_id == job_id


async def _is_stalled(redis: Any, job_id: str) -> bool:
    """Whether ``job_id`` is no live run.

    Stalled: none named, not found, complete without a successor, or waiting in its queue with its
    definition expired (arq runs a job only while its definition key exists).
    """
    if not job_id:
        return True
    status = await (await job_handle(redis, job_id)).status()
    if status in (JobStatus.not_found, JobStatus.complete):
        return True
    if status in (JobStatus.queued, JobStatus.deferred):
        return not await redis.exists(job_key_prefix + job_id)
    return False


async def resume_schedule(redis: Any, schedule_name: str) -> bool:
    """Clear the schedule's ``paused`` flag and leave it with a live job; ``False`` when none is stored.

    A run that came while the schedule was paused is not made up: its waiting job is replaced by one due
    at the cadence's next run from now. A job that is executing is kept, since it enqueues its own
    replacement. A lost job is replaced, paused or not, due at the stored next run while that is ahead.
    """
    settings = arq_settings()
    key = settings.arq_schedule_key(schedule_name)
    async with schedule_lock(redis, schedule_name):
        data = await redis.hgetall(key)
        if not data:
            return False
        paused = read_stored_paused(schedule_name, data.get(b"paused"), settings.arq_schedule_pattern)
        job_id = data.get(b"job_id", b"").decode()
        now = datetime.now(UTC)
        next_run_ts = _pending_due_ts(data)
        defer_by = next_run_ts - now.timestamp()
        passed = defer_by <= 0

        if not await _is_stalled(redis, job_id):
            if not (paused and passed) or await _is_executing(redis, job_id):
                await redis.hset(key, "paused", "false")
                return True
            await request_job_abort(await job_handle(redis, job_id))
        if passed:
            cadence = parse_cron_or_interval(data.get(b"cron_or_interval", b"").decode())
            defer_by, next_run_ts = next_run_after(cadence, now)
        await _enqueue_pending_job(redis, schedule_name, defer_by, next_run_ts, {"paused": "false"})
        return True


async def _is_executing(redis: Any, job_id: str) -> bool:
    """Whether a worker has picked ``job_id`` up and not finished it."""
    return await (await job_handle(redis, job_id)).status() == JobStatus.in_progress


async def recover_stalled_schedules(ctx: dict[str, Any]) -> None:
    """Startup watchdog: restart running schedules whose pending job is missing, not found, complete, or expired.

    A restarted schedule runs at its stored next run, or at once where that has passed.

    A per-schedule failure is not fatal: it is logged and recorded onto that schedule's
    hash (``recovery_error`` / ``recovery_failed_at``) so it is operator-visible via
    the schedule read tools, and cleared by the next run queued for the schedule or by a later
    tick that finds the running schedule healthy.
    """
    redis = ctx["redis"]
    settings = arq_settings()
    logger.info("Watchdog: checking for stalled schedules...")

    recovered_count = 0

    for name, data in (await read_schedule_hashes(redis)).items():
        key = settings.arq_schedule_key(name)
        try:
            if read_stored_paused(name, data.get(b"paused"), settings.arq_schedule_pattern):
                continue

            # The read picks candidates only: a transition may have named a run it has not
            # yet enqueued, so the stall is decided again under the schedule lock.
            if await _is_stalled(redis, data.get(b"job_id", b"").decode("utf-8")):
                now_ts = datetime.now(UTC).timestamp()
                next_run_ts = max(_pending_due_ts(data), now_ts)
                restarted = await safe_schedule_transition(
                    redis,
                    name,
                    defer_by=next_run_ts - now_ts,
                    last_scheduled_ts=next_run_ts,
                    proceed_if=partial(_is_stalled, redis),
                )
                # None: the schedule was deleted, or its run is live under the lock.
                if restarted is not None:
                    logger.warning("Watchdog: schedule '%s' was stalled; restarted.", name)
                    recovered_count += 1

            # This tick processed the running schedule without raising: a recorded
            # transient error no longer applies, so it stops reading as errored.
            await _clear_recovery_error(redis, name)

        except Exception as exc:
            # One broken schedule must not stop recovery of the rest. The fault is
            # recorded onto the schedule's own hash so an operator reading it sees
            # the terminal error state, not only a recurring log line. The existence
            # check and the write share the per-schedule lock (every delete takes it
            # too), so a hash gone before the write is not resurrected as a zombie.
            logger.error("Watchdog error checking schedule %s", key, exc_info=True)
            async with schedule_lock(redis, name):
                if await redis.exists(key):
                    await redis.hset(
                        key,
                        mapping={
                            "recovery_error": repr(exc),
                            "recovery_failed_at": datetime.now(UTC).isoformat(),
                        },
                    )

    logger.info("Watchdog: recovery complete. Restarted %d schedules.", recovered_count)


#: How late an interval's run is still made: past it, the interval starts anew.
_LATEST = timedelta(seconds=60)

#: The seconds between two looks of a due schedule at the run it waits for.
_HOLD_SECONDS = 1.0


def _next_slot(cron_or_interval: int | float | str, slot: datetime) -> datetime:
    """The schedule's next run after its run of ``slot``.

    An interval's run up to a minute late is still made; past that, and for a crontab's run already
    late, the next run is the cadence's first from now.
    """
    now = datetime.now(UTC)
    if isinstance(cron_or_interval, str):
        next_time = croniter(cron_or_interval, slot).get_next(datetime)
        return next_time if next_time >= now else croniter(cron_or_interval, now).get_next(datetime)
    next_time = slot + timedelta(seconds=cron_or_interval)
    return next_time if next_time >= now - _LATEST else now + timedelta(seconds=cron_or_interval)


def _is_passed_over(
    cron_or_interval: int | float | str, slot: datetime, now: datetime, *, running: bool, held: bool
) -> bool:
    """Whether the run of ``slot`` is not made, since it came while the schedule's last run was going on.

    A crontab's is passed over at once; an interval's is held until that run ends, and is passed over
    when it is more than a minute late by then.
    """
    if isinstance(cron_or_interval, str):
        return running
    return held and not running and slot < now - _LATEST


async def _move_on(
    ctx: dict[str, Any],
    schedule_name: str,
    next_run_ts: float,
    *,
    started_run: str | None = None,
    held: bool = False,
) -> None:
    """Defer the driver's replacement to ``next_run_ts``, or to the next look at the run it is ``held`` for.

    ``started_run`` is recorded as the last run the schedule started. Nothing is written once this
    driver's job is no longer the recorded pending job.
    """
    await safe_schedule_transition(
        ctx["redis"],
        schedule_name,
        defer_by=_HOLD_SECONDS if held else next_run_ts - datetime.now(UTC).timestamp(),
        last_scheduled_ts=next_run_ts,
        mapping_updates=None if started_run is None else {"run_job_id": started_run},
        proceed_if=partial(_still_names, ctx["job_id"]),
        held=held,
    )


async def task_scheduler(ctx: dict[str, Any], schedule_name: str, held: bool = False) -> None:
    """Self-rescheduling worker function driving one schedule.

    When due it enqueues the target (unless paused), then defers its own replacement, due at the
    schedule's own next time and conditioned on this job still being the recorded pending job. It
    never waits for the target or reads its result. A schedule's runs follow one another all the
    same: the hash names the last run started, and while that run is queued or going on, an
    interval's due run is held, by a replacement that looks again shortly (``held``: this job is
    one), and a crontab's is passed over (:func:`_is_passed_over`).

    A stale invocation exits without running the target, so a schedule never fires twice.
    A later pickup of this same job (arq takes it up again after a worker died inside its
    run, or after a cold stop cancelled it) never fires the target again, since the cut run
    may already have fired it: it only moves the schedule on to its next run.
    """
    settings = arq_settings()
    redis = ctx["redis"]
    job_id = ctx["job_id"]

    data = await redis.hgetall(settings.arq_schedule_key(schedule_name))

    # The schedule was deleted while this job was pending, or the abort marker names this job: no run.
    if not data or data.get(b"aborted", b"").decode("utf-8") == job_id:
        return

    # Only the recorded pending job drives the schedule.
    if data.get(b"job_id", b"").decode("utf-8") != job_id:
        logger.info("Schedule '%s': job %s is no longer the pending job; skipping.", schedule_name, job_id)
        return

    paused = read_stored_paused(schedule_name, data.get(b"paused"), settings.arq_schedule_pattern)
    target = data.get(b"target", b"").decode("utf-8")
    args = meteorjson.loads(data.get(b"args", b"[]"))
    kwargs = meteorjson.loads(data.get(b"kwargs", b"{}"))
    cron_or_interval = parse_cron_or_interval(data.get(b"cron_or_interval", b"").decode("utf-8"))

    now = datetime.now(UTC)
    slot_ts = _pending_due_ts(data)
    slot = datetime.fromtimestamp(slot_ts, tz=UTC) if slot_ts else now
    # Named after this job, so a later pickup finds the run a cut one started.
    run_id = f"{job_id}-run"

    if ctx["job_try"] > 1:
        logger.warning(
            "Schedule '%s': job %s was picked up again (try %d) after its run was cut; "
            "the fire is not repeated and the schedule moves on to its next run.",
            schedule_name,
            job_id,
            ctx["job_try"],
        )
        started_run = None if await _is_stalled(redis, run_id) else run_id
        await _move_on(ctx, schedule_name, _next_slot(cron_or_interval, slot).timestamp(), started_run=started_run)
        return

    if paused:
        await _move_on(ctx, schedule_name, _next_slot(cron_or_interval, slot).timestamp())
        return

    running = not await _is_stalled(redis, data.get(b"run_job_id", b"").decode("utf-8"))
    if _is_passed_over(cron_or_interval, slot, now, running=running, held=held):
        _, next_run_ts = next_run_after(cron_or_interval, now)
        await _move_on(ctx, schedule_name, next_run_ts)
        return
    if running:
        await _move_on(ctx, schedule_name, slot.timestamp(), held=True)
        return

    try:
        run = await redis.enqueue_job(target, *args, _job_id=run_id, _queue_name=settings.queue_name, **kwargs)
        if run is None:
            raise RuntimeError(f"Schedule '{schedule_name}': arq did not confirm that its run {run_id} was queued")
    finally:
        await _move_on(ctx, schedule_name, _next_slot(cron_or_interval, slot).timestamp(), started_run=run_id)
