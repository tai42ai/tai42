"""The Celery schedule store: each schedule a RedBeat entry firing ``tool_execution``.

A schedule is RedBeat's entry hash ``redbeat:{name}`` (its ``definition`` field holds the
name, args, kwargs, cadence and RedBeat's ``enabled`` flag, the negation of ``paused``; its ``meta``
field the last run and a next run set by hand) plus its member in the schedule zset
``redbeat::schedule``, keyed by the entry key and scored with the next run's timestamp in whole
seconds. ``meta`` decides when Beat fires the entry (:mod:`~tai42_backend_celery.core.entry_firing`)
and the score when Beat loads it, so the two are always written together. Every entry is a zset
member, paused or not: Beat passes over a paused entry's runs and moves its next run on.
The hash's ``fire_error`` field holds the refusal of the entry's last fire, a
``ScheduleRowError`` dump, and its ``ownership`` field the schedule's ownership fields, a
``ScheduleOwnership`` dump.
The reads go through the host's pooled Redis client; the write saves through RedBeat itself.
A name is taken bare or with RedBeat's key prefix.
"""

from __future__ import annotations

import asyncio
import json
import math
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from celery.schedules import ParseException
from redbeat import RedBeatSchedulerEntry
from redbeat.decoder import RedBeatJSONEncoder
from tai42_contract.app import tai42_app
from tai42_contract.backend import (
    CrontabCadence,
    IntervalCadence,
    ScheduleOwnership,
    ScheduleRecord,
    ScheduleRowError,
    StoredSchedule,
)
from tai42_kit.backend import fired_kwargs, read_stored_ownership
from tai42_kit.clients.impl.redis import RedisClient

from tai42_backend_celery.core.app import celery_app
from tai42_backend_celery.core.redbeat_mapping import from_redbeat, to_celery_schedule, to_redbeat
from tai42_backend_celery.core.settings import CelerySettings, celery_settings
from tai42_backend_celery.core.tasks import TOOL_EXECUTION_TASK, tool_execution

#: The entry-hash field holding the refusal of the entry's last fire.
_FIRE_ERROR_FIELD = "fire_error"

#: The hash field holding the schedule's ownership fields.
_OWNERSHIP_FIELD = "ownership"


def _redbeat_redis() -> AbstractAsyncContextManager[Any]:
    """The pooled async Redis client for the RedBeat store, typed ``Any``.

    It connects with the full ``CELERY_REDBEAT_*`` connection settings, read as bytes
    (:func:`_text` decodes). redis-py annotates each command as a sync/async union that
    cannot be awaited as-is.
    """
    return tai42_app.clients.client_ctx(
        RedisClient, **{**celery_settings().redbeat.client_kwargs(), "decode_responses": False}
    )


def _text(value: Any) -> Any:
    """Decode Redis bytes to text (the pooled client may return either)."""
    return value.decode() if isinstance(value, bytes | bytearray) else value


async def _read_entry(
    r: Any, settings: CelerySettings, key: str
) -> tuple[dict[str, Any], float | None, ScheduleRowError | None, ScheduleOwnership] | None:
    """The entry's parsed ``definition``, its zset score, its fire error and its ownership, read at one server instant.

    One MULTI/EXEC pipeline reads them, so a concurrent delete and re-create cannot show a
    state the store never passed through. ``None`` when the entry and its member are both
    gone; a member with no ``definition`` beside it raises ``KeyError``.
    """
    async with r.pipeline(transaction=True) as pipe:
        pipe.hget(key, "definition")
        pipe.zscore(settings.redbeat_schedule_key, key)
        pipe.hget(key, _FIRE_ERROR_FIELD)
        pipe.hget(key, _OWNERSHIP_FIELD)
        definition, score, fire_error, ownership = await pipe.execute()
    if not definition:
        if score is None:
            return None
        raise KeyError(f"schedule zset lists {key!r} but hash {key!r} has no 'definition'")
    return (
        json.loads(_text(definition)),
        None if score is None else float(score),
        None if fire_error is None else ScheduleRowError.model_validate_json(fire_error),
        read_stored_ownership(key.removeprefix(settings.redbeat_key_prefix), ownership, key),
    )


def _stored(
    settings: CelerySettings,
    key: str,
    definition: dict[str, Any],
    score: float | None,
    error: ScheduleRowError | None,
    ownership: ScheduleOwnership,
) -> StoredSchedule:
    return StoredSchedule(
        name=key.removeprefix(settings.redbeat_key_prefix),
        args=list(definition.get("args") or []),
        kwargs=dict(definition.get("kwargs") or {}),
        cadence=from_redbeat(definition["schedule"]),
        paused=_paused(key, definition),
        ownership=ownership,
        next_run_at_ts=score,
        error=error,
    )


def _paused(key: str, definition: dict[str, Any]) -> bool:
    """The negation of the definition's ``enabled`` flag; a definition without a boolean one raises ``ValueError``."""
    enabled = definition.get("enabled")
    if enabled is True or enabled is False:
        return not enabled
    raise ValueError(f"RedBeat entry {key!r} carries no boolean 'enabled' flag in its definition, got {enabled!r}")


class CeleryScheduleStore:
    """The RedBeat store of Celery's schedules."""

    def check_cadence(self, cadence: IntervalCadence | CrontabCadence) -> None:
        """Raise ``ValueError`` for a cadence Beat cannot fire: one Celery cannot build or with no next run.

        Celery raises ``ParseException`` for a field it cannot parse and ``RuntimeError`` for a crontab
        matching no time; both are raised again as ``ValueError``.
        """
        try:
            to_celery_schedule(cadence).remaining_estimate(datetime.now(UTC))
        except (ParseException, RuntimeError) as exc:
            raise ValueError(str(exc)) from exc

    @property
    def holds_paused(self) -> bool:
        """``True``: a paused entry keeps its hash and its zset member, its ``enabled`` flag off."""
        return True

    async def write(self, record: ScheduleRecord) -> None:
        """Save ``record`` as the RedBeat entry of its name, its next run the cadence's from now.

        RedBeat's save keeps the ``meta`` of an entry already stored; its reschedule then replaces it,
        so the last run and the set next run of a replaced schedule are dropped.
        The ownership field is written first: an entry with no ``definition`` yet reads as no entry,
        and RedBeat's save writes its own fields beside it.
        """
        async with _redbeat_redis() as r:
            await r.hset(
                celery_settings().redbeat_task_key(record.name), _OWNERSHIP_FIELD, record.ownership.model_dump_json()
            )
        entry = RedBeatSchedulerEntry(
            name=record.name,
            task=TOOL_EXECUTION_TASK,
            schedule=to_celery_schedule(record.cadence),
            args=record.args,
            kwargs=fired_kwargs(record, celery_settings().tool_name_arg),
            enabled=not record.paused,
            app=celery_app,
        )
        await asyncio.to_thread(entry.save)
        await asyncio.to_thread(entry.reschedule)

    async def exists(self, name: str) -> bool:
        """Whether the entry hash of ``name`` exists."""
        async with _redbeat_redis() as r:
            return bool(await r.exists(celery_settings().redbeat_task_key(name)))

    async def read(self, name: str) -> StoredSchedule | None:
        """The entry of ``name``, its next run the zset score (``None`` for one being deleted, its member gone)."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            entry = await _read_entry(r, settings, key)
        return None if entry is None else _stored(settings, key, *entry)

    async def read_all(self) -> list[StoredSchedule]:
        """Every entry, paused or not: each is a member of the schedule zset."""
        settings = celery_settings()
        async with _redbeat_redis() as r:
            keys = [_text(member) for member in await r.zrange(settings.redbeat_schedule_key, 0, -1)]
            stored: list[StoredSchedule] = []
            for key in keys:
                entry = await _read_entry(r, settings, key)
                if entry is not None:
                    stored.append(_stored(settings, key, *entry))
        return stored

    async def delete(self, name: str) -> bool:
        """Remove the zset member, then the entry hash (RedBeat's own order, no dangling member)."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            if not await r.exists(key):
                return False
            await r.zrem(settings.redbeat_schedule_key, key)
            await r.delete(key)
        return True

    async def set_paused(self, name: str, paused: bool) -> bool:
        """Set the definition's flag alone: the entry keeps its next run, which Beat passes over while paused."""
        key = celery_settings().redbeat_task_key(name)
        async with _redbeat_redis() as r:
            definition = await r.hget(key, "definition")
            if not definition:
                return False
            parsed = json.loads(_text(definition))
            parsed["enabled"] = not paused
            await r.hset(key, "definition", json.dumps(parsed))
        return True

    async def set_ownership(self, name: str, ownership: ScheduleOwnership) -> bool:
        """Write the entry hash's ``ownership`` where the entry's definition exists."""
        key = celery_settings().redbeat_task_key(name)
        async with _redbeat_redis() as r:
            if not await r.hexists(key, "definition"):
                return False
            await r.hset(key, _OWNERSHIP_FIELD, ownership.model_dump_json())
        return True

    async def set_fire_error(self, name: str, error: ScheduleRowError | None) -> bool:
        """Write the entry hash's ``fire_error`` where the hash exists, or remove the field."""
        key = celery_settings().redbeat_task_key(name)
        async with _redbeat_redis() as r:
            if not await r.exists(key):
                return False
            if error is None:
                await r.hdel(key, _FIRE_ERROR_FIELD)
            else:
                await r.hset(key, _FIRE_ERROR_FIELD, error.model_dump_json())
        return True

    async def run_now(self, name: str) -> bool:
        """Send the entry's job at once, as Beat sends it, paused or not; the entry and its next run are kept."""
        key = celery_settings().redbeat_task_key(name)
        async with _redbeat_redis() as r:
            definition = await r.hget(key, "definition")
        if not definition:
            return False
        parsed = json.loads(_text(definition))
        await asyncio.to_thread(tool_execution.apply_async, args=parsed["args"], kwargs=parsed["kwargs"])
        return True

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Rewrite the cadence, the next run, or both, in one transaction.

        A given next run is written to the entry's ``meta``, where Beat reads it, and its whole second
        to the score. A new cadence alone starts from now, as :meth:`write` leaves a new entry: the
        last run is now, a next run set before is dropped, and the score is the cadence's next time.
        """
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            async with r.pipeline(transaction=True) as pipe:
                pipe.hget(key, "definition")
                pipe.hget(key, "meta")
                stored_definition, stored_meta = await pipe.execute()
            if not stored_definition:
                return False
            definition, meta = json.loads(_text(stored_definition)), json.loads(_text(stored_meta))
            if cadence is not None:
                definition["schedule"] = to_redbeat(cadence)
            if next_run_at_ts is not None:
                meta["next_run_at"] = float(next_run_at_ts)
                score = math.floor(next_run_at_ts)
            else:
                assert cadence is not None  # noqa: S101 the contract gives at least one change
                started = RedBeatSchedulerEntry(name=name, schedule=to_celery_schedule(cadence), app=celery_app)
                meta.pop("next_run_at", None)
                meta["last_run_at"] = started.last_run_at
                score = started.score
            async with r.pipeline(transaction=True) as pipe:
                pipe.hset(key, "definition", json.dumps(definition))
                pipe.hset(key, "meta", json.dumps(meta, cls=RedBeatJSONEncoder))
                pipe.zadd(settings.redbeat_schedule_key, {key: score})
                await pipe.execute()
        return True
