"""The RQ schedule store: each schedule an rq-scheduler job firing ``tool_execution``.

A schedule is the scheduled job whose id is its name, plus its member in the scheduler's zset,
scored with the next run's timestamp. The job ``meta`` mirrors the cadence (the interval seconds
or the cron string), so a read rebuilds it, and holds the schedule's ownership fields under
``ownership`` (a ``ScheduleOwnership`` dump). The scheduler holds no paused job: no stored
schedule is paused. The job hash's ``fire_error`` field holds the words of the schedule's failed
fire, or of its removed target, a ``ScheduleRowError`` dump; RQ rewrites a job hash field by field,
so the field outlives the job's own saves and goes with the hash. The scheduler API and the ``Job``
accessors are blocking, so every call runs on a thread over the pooled sync Redis client.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, cast, override

from rq.exceptions import NoSuchJobError
from rq.job import validate_job_id
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleRecord,
    ScheduleRowError,
    ScheduleStore,
    StoredSchedule,
)
from tai42_kit.backend import (
    UnsupportedBackendTool,
    error_written_since_read,
    fired_kwargs,
    read_stored_ownership,
    rekeyed_kwargs,
)
from tai42_kit.clients import client_ctx
from tai42_kit.clients.impl.redis import SyncRedisClient
from tai42_kit.utils.runtime.schedule_util import normalize_schedule

from tai42_backend_rq.backend import RqBackend
from tai42_backend_rq.job_description import tool_job_description
from tai42_backend_rq.schedules import (
    apply_normalized_schedule,
    queue_schedule_entry,
    schedule_entry_for,
    scheduler_for,
)
from tai42_backend_rq.settings import rq_client_kwargs, rq_settings
from tai42_backend_rq.tasks import tool_execution

#: The job-hash field holding the words of the schedule's failed fire, or of its removed target.
_FIRE_ERROR_FIELD = "fire_error"

#: The job-meta key holding the schedule's ownership fields.
_OWNERSHIP_META = "ownership"


def _sync_redis() -> AbstractAsyncContextManager[Any]:
    """The pooled sync Redis client for the blocking scheduler and ``Job`` APIs, typed ``Any``.

    redis-py shares one command stub between its sync and async clients, so the erasure keeps each
    call sound.
    """
    return client_ctx(SyncRedisClient, **rq_client_kwargs())


def _cadence_from_meta(name: str, meta: dict[str, Any]) -> IntervalCadence | CrontabCadence:
    """The cadence a scheduled job's ``meta`` mirrors (interval seconds or cron string); neither raises."""
    if meta.get("interval"):
        return normalize_schedule(meta["interval"])
    if meta.get("cron_string"):
        return normalize_schedule(meta["cron_string"])
    raise ValueError(
        f"Schedule {name!r} has no 'interval' or 'cron_string' in its job meta; cannot reconstruct its schedule"
    )


def _read_fire_error(stored: bytes | None) -> ScheduleRowError | None:
    """The error a job hash's ``fire_error`` field holds, ``None`` where the field is absent."""
    return None if stored is None else ScheduleRowError.model_validate_json(stored)


def _queue_fire_error(pipe: Any, key: str, error: ScheduleRowError | None) -> None:
    """Queue the write of the job hash's ``fire_error``, or the field's removal."""
    if error is None:
        pipe.hdel(key, _FIRE_ERROR_FIELD)
    else:
        pipe.hset(key, _FIRE_ERROR_FIELD, error.model_dump_json())


def _stored(name: str, job: Any, next_run_at_ts: float | None, fire_error: bytes | None) -> StoredSchedule:
    meta = dict(job.meta or {})
    return StoredSchedule(
        name=name,
        args=list(job.args),
        kwargs=dict(job.kwargs),
        cadence=_cadence_from_meta(name, meta),
        paused=False,
        ownership=read_stored_ownership(name, meta.get(_OWNERSHIP_META), f"job {name!r} meta"),
        next_run_at_ts=next_run_at_ts,
        error=_read_fire_error(fire_error),
    )


def _fetch(scheduler: Any, r: Any, name: str) -> Any | None:
    """The scheduled job named ``name``, or ``None`` when the scheduler holds none."""
    if name not in scheduler:
        return None
    try:
        return scheduler.job_class.fetch(name, connection=r)
    except NoSuchJobError:
        return None


class RqScheduleStore(ScheduleStore):
    """The rq-scheduler store of RQ's schedules."""

    def check_name(self, name: str) -> None:
        """Raise ``ValueError`` for a name RQ takes as no job's id: a schedule is the job whose id is its name."""
        try:
            validate_job_id(name)
        except ValueError as exc:
            raise ValueError("a name holds only letters, numbers, underscores and dashes") from exc

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        """Raise ``ValueError`` for a cadence the rq scheduler cannot fire: one with no scheduler entry.

        :func:`~tai42_backend_rq.schedules.schedule_entry_for` is the one place that decides it.
        """
        schedule_entry_for(cadence)

    @property
    def holds_paused(self) -> bool:
        """``False``: the rq scheduler holds no paused job."""
        return False

    async def write(self, record: ScheduleRecord) -> None:
        """Create or replace the scheduled job of ``record``'s name in one transaction.

        The rq scheduler holds no paused schedule, so a record with ``paused=True`` raises
        ``ValueError`` rather than being written as an active one.
        """
        if record.paused:
            raise ValueError(f"schedule {record.name!r} has paused=True; the rq backend holds no paused schedule")
        kwargs = fired_kwargs(record, rq_settings().tool_name_arg)
        description = await tool_job_description(record.args, kwargs)
        async with _sync_redis() as r:
            await apply_normalized_schedule(
                r,
                record.cadence,
                tool_execution,
                record.args,
                kwargs,
                record.name,
                description=description,
                extra_meta={_OWNERSHIP_META: record.ownership.model_dump_json()},
            )

    async def exists(self, name: str) -> bool:
        """Whether the scheduler's zset holds ``name``."""
        async with _sync_redis() as r:
            return await asyncio.to_thread(r.zscore, rq_settings().rq_scheduler_zset, name) is not None

    async def read(self, name: str) -> StoredSchedule | None:
        """The scheduled job of ``name``, its next run the zset score."""
        async with _sync_redis() as r:
            scheduler = scheduler_for(r)

            def _read() -> StoredSchedule | None:
                job = _fetch(scheduler, r, name)
                if job is None:
                    return None
                settings = rq_settings()
                score = r.zscore(settings.rq_scheduler_zset, name)
                fire_error = r.hget(settings.rq_job_key(name), _FIRE_ERROR_FIELD)
                return _stored(name, job, None if score is None else float(score), fire_error)

            return await asyncio.to_thread(_read)

    async def read_all(self) -> list[StoredSchedule]:
        """Every scheduled job, each with its next run (the scheduler reports a naive time as UTC)."""
        async with _sync_redis() as r:
            scheduler = scheduler_for(r)

            def _read() -> list[StoredSchedule]:
                settings = rq_settings()
                pairs = cast("list[tuple[Any, datetime]]", list(scheduler.get_jobs(with_times=True)))
                pipe = r.pipeline(transaction=False)
                for job, _ in pairs:
                    pipe.hget(settings.rq_job_key(job.id), _FIRE_ERROR_FIELD)
                fire_errors = pipe.execute()
                stored: list[StoredSchedule] = []
                for (job, next_run), fire_error in zip(pairs, fire_errors, strict=True):
                    run_at = next_run.replace(tzinfo=UTC) if next_run.tzinfo is None else next_run
                    stored.append(_stored(job.id, job, run_at.timestamp(), fire_error))
                return stored

            return await asyncio.to_thread(_read)

    async def delete(self, name: str) -> bool:
        """Remove the zset member and the job hash in one transaction, so no act finds one without the other."""
        settings = rq_settings()
        async with _sync_redis() as r:

            def _delete() -> bool:
                with r.pipeline() as pipe:
                    pipe.zrem(settings.rq_scheduler_zset, name)
                    pipe.delete(settings.rq_job_key(name))
                    stored, _ = pipe.execute()
                return bool(stored)

            return await asyncio.to_thread(_delete)

    @override
    async def set_paused(self, name: str, paused: bool) -> bool:
        """Never called: the store holds no paused schedule (:attr:`holds_paused`), so it raises."""
        raise UnsupportedBackendTool(RqBackend.label, "a paused schedule")

    async def _edited(self, name: str, edit: Callable[[Any, Any], None]) -> bool:
        """Change the scheduled job of ``name`` in one transaction on the job as it stands; ``False`` when none is held.

        ``edit`` is handed the transaction to queue its writes on and the job. The transaction watches the job's
        hash, which a delete removes with the zset member, and is decided again when the hash changed under it, so
        a schedule deleted meanwhile stays deleted.
        """
        async with _sync_redis() as r:
            scheduler = scheduler_for(r)

            def change(pipe: Any) -> bool:
                job = _fetch(scheduler, r, name)
                if job is None:
                    return False
                pipe.multi()
                edit(pipe, job)
                return True

            return await asyncio.to_thread(
                r.transaction, change, rq_settings().rq_job_key(name), value_from_callable=True
            )

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        """Write the scheduled job's ``ownership`` meta and the ``runs_as`` pair in its kwargs."""

        def edit(pipe: Any, job: Any) -> None:
            job.kwargs = rekeyed_kwargs(job.kwargs, record)
            job.meta[_OWNERSHIP_META] = record.stored_ownership().model_dump_json()
            job.save(pipeline=pipe)

        return await self._edited(name, edit)

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        """Write the job hash's ``fire_error``, or remove the field."""
        key = rq_settings().rq_job_key(name)

        def edit(pipe: Any, _job: Any) -> None:
            _queue_fire_error(pipe, key, error)

        return await self._edited(name, edit)

    async def set_fire_outcome(
        self, name: str, outcome: ScheduleRowError | None, *, read: ScheduleRowError | None
    ) -> bool:
        """Decide and write the job hash's ``fire_error`` in one transaction that watches the hash.

        The field is read once the hash is watched, so an error written after that decides it again.
        """
        key = rq_settings().rq_job_key(name)

        def edit(pipe: Any, job: Any) -> None:
            found = _read_fire_error(job.connection.hget(key, _FIRE_ERROR_FIELD))
            if not error_written_since_read(found, read):
                _queue_fire_error(pipe, key, outcome)

        return await self._edited(name, edit)

    async def run_now(self, name: str) -> bool:
        """Queue a fire of the scheduled job at once, as a job of its own; its next run is left as it is."""
        async with _sync_redis() as r:
            scheduler = scheduler_for(r)

            def _run() -> bool:
                job = _fetch(scheduler, r, name)
                if job is None:
                    return False
                scheduler.run_by_hand(job)
                return True

            return await asyncio.to_thread(_run)

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Replace the job under a new cadence, or move its next run in place.

        A new cadence replaces the job under the same id, in one transaction, with its args, kwargs,
        description and custom meta; the replaced kind's meta key is dropped, so it reads back as one
        kind. It runs first at ``next_run_at_ts``, or, when none is given, at the new cadence's next time from
        now (:func:`~tai42_backend_rq.schedules.schedule_entry_for`). A next run
        alone moves the job's next execution in place (for a crontab, only that one run).
        """
        if cadence is None:
            if next_run_at_ts is None:
                raise ValueError(f"the change of schedule {name!r} gives neither a cadence nor a next run")
            next_run = {name: math.floor(next_run_at_ts)}
            return await self._edited(name, lambda pipe, _job: pipe.zadd(rq_settings().rq_scheduler_zset, next_run))
        first_run_at = None if next_run_at_ts is None else datetime.fromtimestamp(next_run_at_ts, tz=UTC)

        def replace(pipe: Any, job: Any) -> None:
            entry = schedule_entry_for(
                cadence,
                extra_meta={k: v for k, v in dict(job.meta or {}).items() if k not in ("interval", "cron_string")},
                first_run_at=first_run_at,
            )
            queue_schedule_entry(pipe, entry, tool_execution, job.args, job.kwargs, name, description=job.description)

        return await self._edited(name, replace)
