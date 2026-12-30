"""The arq schedule store: each schedule a Redis hash plus the pending job that fires it.

A schedule is the hash ``<ARQ_QUEUE_NAME>:schedule:{name}``: the fired target, its args and kwargs (JSON),
the cadence dump (``schedule``), its compact ``cron_or_interval`` form, the ``paused`` flag,
the pending job (``job_id``, its due time ``last_scheduled_ts``), its ownership fields
(``ownership``, a ``ScheduleOwnership`` dump), and the words of its failed fire or of its removed
target (``fire_error``, a ``ScheduleRowError`` dump) beside the startup watchdog's recovery failure. A paused
schedule keeps its hash and its pending job, which fires without effect. Every state change runs under the
per-schedule lock (:func:`~tai42_backend_arq.scheduler.schedule_lock`), so an existence check
made under it stays true for the write that follows.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import meteorjson
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    OwnedSchedule,
    ScheduleRecord,
    ScheduleRowError,
    StoredSchedule,
)
from tai42_kit.backend import error_written_since_read, fired_kwargs, read_stored_ownership, rekeyed_kwargs

from tai42_backend_arq import pool
from tai42_backend_arq.jobs import assert_queued
from tai42_backend_arq.records import (
    derive_cron_or_interval,
    next_run_after,
    read_stored_cadence,
    read_stored_paused,
)
from tai42_backend_arq.schedule_hashes import read_schedule_hashes
from tai42_backend_arq.scheduler import abort_schedule_task, resume_schedule, safe_schedule_transition, schedule_lock
from tai42_backend_arq.settings import arq_settings, stored_json


def _decode_optional(value: bytes | None) -> str | None:
    """Decode an optional schedule-hash field, ``None`` when the field is absent."""
    return value.decode() if value else None


#: The hash field holding the words of the schedule's failed fire, or of its removed target.
_FIRE_ERROR_FIELD = "fire_error"

#: The hash field holding the schedule's ownership fields.
_OWNERSHIP_FIELD = "ownership"


def _row_error(data: dict[bytes, bytes]) -> ScheduleRowError | None:
    """The later of the two failures a schedule hash records: the watchdog's recovery and its ``fire_error``."""
    errors: list[ScheduleRowError] = []
    message = _decode_optional(data.get(b"recovery_error"))
    if message is not None:
        errors.append(ScheduleRowError(message=message, at_iso=_decode_optional(data.get(b"recovery_failed_at"))))
    fire_error = data.get(_FIRE_ERROR_FIELD.encode())
    if fire_error is not None:
        errors.append(ScheduleRowError.model_validate_json(fire_error))
    return max(errors, key=lambda error: error.at_iso or "", default=None)


def _stored(name: str, data: dict[bytes, bytes]) -> StoredSchedule:
    """The schedule a hash holds; a hash in a format this backend does not read raises."""
    next_run_raw = data.get(b"last_scheduled_ts")
    pattern = arq_settings().arq_schedule_pattern
    return StoredSchedule(
        name=name,
        args=meteorjson.loads(data.get(b"args", b"[]")),
        kwargs=meteorjson.loads(data.get(b"kwargs", b"{}")),
        cadence=read_stored_cadence(name, data.get(b"schedule"), pattern),
        paused=read_stored_paused(name, data.get(b"paused"), pattern),
        ownership=read_stored_ownership(name, data.get(_OWNERSHIP_FIELD.encode()), pattern),
        next_run_at_ts=float(next_run_raw) if next_run_raw else None,
        error=_row_error(data),
    )


async def _write_fire_error(arq_redis: Any, key: str, error: ScheduleRowError | None) -> None:
    """Write the hash's ``fire_error``, or remove the field."""
    if error is None:
        await arq_redis.hdel(key, _FIRE_ERROR_FIELD)
    else:
        await arq_redis.hset(key, _FIRE_ERROR_FIELD, error.model_dump_json())


class ArqScheduleStore:
    """The Redis-hash store of arq's schedules."""

    def check_name(self, name: str) -> None:
        """Take every name: a schedule's name is the end of its hash's key, which holds any text."""

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        """Raise ``ValueError`` for a cadence the arq scheduler cannot fire.

        The scheduler re-arms an interval on its own clock only, so a relative one is refused; a crontab
        is refused where it has no next run (:func:`~tai42_backend_arq.records.next_run_after`).
        """
        if isinstance(cadence, IntervalCadence):
            if cadence.relative:
                raise ValueError(
                    "relative interval schedules (relative=True) are not supported: "
                    "the arq scheduler re-arms an interval on its own clock"
                )
            return
        next_run_after(cadence.expression)

    @property
    def holds_paused(self) -> bool:
        """``True``: a paused schedule keeps its hash, its ``paused`` flag ``true``."""
        return True

    async def write(self, record: ScheduleRecord) -> None:
        """Write ``record``'s hash and replace its pending job, due at the cadence's next run from now."""
        cron_or_interval = derive_cron_or_interval(record.cadence)
        defer_by, last_scheduled_ts = next_run_after(cron_or_interval, datetime.now(UTC))
        mapping_updates = {
            "target": "tool_execution",
            "args": stored_json(record.args),
            "kwargs": stored_json(fired_kwargs(record, arq_settings().tool_name_arg)),
            "schedule": record.cadence.model_dump_json(),
            "cron_or_interval": str(cron_or_interval),
            "paused": "true" if record.paused else "false",
            _OWNERSHIP_FIELD: record.ownership.model_dump_json(),
        }
        async with pool.arq_connection() as arq_redis:
            await safe_schedule_transition(
                arq_redis,
                record.name,
                defer_by=defer_by,
                last_scheduled_ts=last_scheduled_ts,
                mapping_updates=mapping_updates,
            )

    async def exists(self, name: str) -> bool:
        """Whether the schedule hash of ``name`` exists."""
        async with pool.arq_connection() as arq_redis:
            return bool(await arq_redis.exists(arq_settings().arq_schedule_key(name)))

    async def read(self, name: str) -> StoredSchedule | None:
        """The schedule hash of ``name``, its next run the pending job's due time."""
        async with pool.arq_connection() as arq_redis:
            data = await arq_redis.hgetall(arq_settings().arq_schedule_key(name))
        return _stored(name, data) if data else None

    async def read_all(self) -> list[StoredSchedule]:
        """Every schedule hash a key scan finds."""
        async with pool.arq_connection() as arq_redis:
            return [_stored(name, data) for name, data in (await read_schedule_hashes(arq_redis)).items()]

    async def delete(self, name: str) -> bool:
        """Abort the pending job, then remove the hash."""
        key = arq_settings().arq_schedule_key(name)
        async with pool.arq_connection() as arq_redis, schedule_lock(arq_redis, name):
            if not await arq_redis.exists(key):
                return False
            await abort_schedule_task(key)
            await arq_redis.delete(key)
        return True

    async def set_paused(self, name: str, paused: bool) -> bool:
        """Write the hash's ``paused`` flag; the pending job reads it when it fires.

        A resume (:func:`~tai42_backend_arq.scheduler.resume_schedule`) also replaces a pending job whose
        run came while the schedule was paused, or that is lost.
        """
        key = arq_settings().arq_schedule_key(name)
        async with pool.arq_connection() as arq_redis:
            if not paused:
                return await resume_schedule(arq_redis, name)
            async with schedule_lock(arq_redis, name):
                if not await arq_redis.exists(key):
                    return False
                await arq_redis.hset(key, "paused", "true")
        return True

    async def set_ownership(self, name: str, record: OwnedSchedule) -> bool:
        """Write the hash's ``ownership`` and the ``runs_as`` pair in its ``kwargs``, under the schedule's lock.

        The kwargs are read under the lock too, and a deleted hash stays deleted.
        """
        key = arq_settings().arq_schedule_key(name)
        async with pool.arq_connection() as arq_redis, schedule_lock(arq_redis, name):
            kwargs = await arq_redis.hget(key, "kwargs")
            if kwargs is None:
                return False
            await arq_redis.hset(
                key,
                mapping={
                    "kwargs": stored_json(rekeyed_kwargs(meteorjson.loads(kwargs), record)),
                    _OWNERSHIP_FIELD: record.stored_ownership().model_dump_json(),
                },
            )
        return True

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        """Write the hash's ``fire_error`` under the schedule's lock, so a deleted hash stays deleted, or remove it.

        A removal creates nothing, so it takes no lock.
        """
        key = arq_settings().arq_schedule_key(name)
        async with pool.arq_connection() as arq_redis:
            if error is None:
                if not await arq_redis.exists(key):
                    return False
                await _write_fire_error(arq_redis, key, None)
                return True
            async with schedule_lock(arq_redis, name):
                if not await arq_redis.exists(key):
                    return False
                await _write_fire_error(arq_redis, key, error)
        return True

    async def set_fire_outcome(
        self, name: str, outcome: ScheduleRowError | None, *, read: ScheduleRowError | None
    ) -> bool:
        """Write ``outcome`` to the hash's ``fire_error`` unless an error was written there since ``read``.

        The field is read and written under the schedule's lock. It alone decides: the watchdog's failure
        beside it is not what this write replaces, and stays.
        """
        key = arq_settings().arq_schedule_key(name)
        async with pool.arq_connection() as arq_redis, schedule_lock(arq_redis, name):
            if not await arq_redis.exists(key):
                return False
            stored = await arq_redis.hget(key, _FIRE_ERROR_FIELD)
            found = None if stored is None else ScheduleRowError.model_validate_json(stored)
            if not error_written_since_read(found, read):
                await _write_fire_error(arq_redis, key, outcome)
        return True

    async def run_now(self, name: str) -> bool:
        """Enqueue the schedule's target once, now; its pending job and cadence are kept.

        A run arq did not confirm as queued raises ``RuntimeError``.
        """
        settings = arq_settings()
        async with pool.arq_connection() as arq_redis:
            data = await arq_redis.hgetall(settings.arq_schedule_key(name))
            if not data:
                return False
            args = meteorjson.loads(data.get(b"args", b"[]"))
            kwargs = meteorjson.loads(data.get(b"kwargs", b"{}"))
            job = await arq_redis.enqueue_job(
                data.get(b"target", b"").decode(), kwargs, *args, _queue_name=settings.queue_name
            )
            assert_queued(job, f"a run of schedule {name!r}")
        return True

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Rewrite the cadence, the next run, or both, replacing the pending job in one transition.

        A new cadence without a next run is due at its first run after now. ``False`` when no
        hash is stored, or when a concurrent delete removed it before the transition.
        """
        async with pool.arq_connection() as arq_redis:
            if not await arq_redis.exists(arq_settings().arq_schedule_key(name)):
                return False
            mapping_updates: dict[str, Any] = {}
            now = datetime.now(UTC)
            if cadence is not None:
                cron_or_interval = derive_cron_or_interval(cadence)
                mapping_updates["schedule"] = cadence.model_dump_json()
                mapping_updates["cron_or_interval"] = str(cron_or_interval)
                if next_run_at_ts is None:
                    _, next_run_at_ts = next_run_after(cron_or_interval, now)
            assert next_run_at_ts is not None  # noqa: S101 the contract gives at least one change
            next_job = await safe_schedule_transition(
                arq_redis,
                name,
                defer_by=next_run_at_ts - now.timestamp(),
                last_scheduled_ts=next_run_at_ts,
                mapping_updates=mapping_updates,
            )
        return next_job is not None
