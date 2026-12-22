"""The Celery schedule store: each schedule a RedBeat entry firing ``tool_execution``.

A schedule is RedBeat's entry hash ``redbeat:{name}`` (its ``definition`` field holds the
name, args, kwargs, cadence and RedBeat's ``enabled`` flag, the negation of ``paused``) plus its
member in the schedule zset ``redbeat::schedule``, keyed by the entry key and scored with the next
run's timestamp. A running entry is a zset member. A paused entry has its flag off, and Beat never
fires it; pausing an entry removes its member and keeps the hash, while one written as paused has a
member. The hash's ``fire_error`` field holds the refusal of the entry's last fire, a
``ScheduleRowError`` dump, and its ``ownership`` field the schedule's ownership fields, a
``ScheduleOwnership`` dump.
The reads go through the host's pooled Redis client; the write saves through RedBeat itself.
A name is taken bare or with RedBeat's key prefix.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any

from celery.schedules import ParseException
from redbeat import RedBeatSchedulerEntry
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
        """``True``: a paused entry keeps its hash, its ``enabled`` flag off."""
        return True

    async def write(self, record: ScheduleRecord) -> None:
        """Save ``record`` as the RedBeat entry of its name; RedBeat computes its next run from the cadence.

        The ownership field is written first: an entry with no ``definition`` yet reads as no entry,
        and RedBeat's save writes its own fields beside it.
        """
        async with _redbeat_redis() as r:
            await r.hset(
                celery_settings().redbeat_task_key(record.name), _OWNERSHIP_FIELD, record.ownership.model_dump_json()
            )
        entry = RedBeatSchedulerEntry(
            name=record.name,
            task="celery.tool_execution",
            schedule=to_celery_schedule(record.cadence),
            args=record.args,
            kwargs=fired_kwargs(record, celery_settings().tool_name_arg),
            enabled=not record.paused,
            app=celery_app,
        )
        await asyncio.to_thread(entry.save)

    async def exists(self, name: str) -> bool:
        """Whether the entry hash of ``name`` exists."""
        async with _redbeat_redis() as r:
            return bool(await r.exists(celery_settings().redbeat_task_key(name)))

    async def read(self, name: str) -> StoredSchedule | None:
        """The entry of ``name``, its next run the zset score (``None`` when it has no member)."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            entry = await _read_entry(r, settings, key)
        return None if entry is None else _stored(settings, key, *entry)

    async def read_all(self) -> list[StoredSchedule]:
        """Every entry: the zset members, then the entry hashes a key scan finds outside the zset.

        The scan finds the entries with no member, as a pause leaves them. RedBeat's own keys (the
        ``redbeat::`` namespace: the zset, its lock, its statics) are left out.
        """
        settings = celery_settings()
        internal_prefix = f"{settings.redbeat_key_prefix}:"
        async with _redbeat_redis() as r:
            keys = [_text(member) for member in await r.zrange(settings.redbeat_schedule_key, 0, -1)]
            seen = set(keys)
            async for scanned in r.scan_iter(match=f"{settings.redbeat_key_prefix}*"):
                key = _text(scanned)
                if key.startswith(internal_prefix) or key in seen:
                    continue
                seen.add(key)
                keys.append(key)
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
        """Set the definition's flag; resuming scores the entry 0 (due at Beat's next tick), pausing drops it."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            definition = await r.hget(key, "definition")
            if not definition:
                return False
            parsed = json.loads(_text(definition))
            parsed["enabled"] = not paused
            await r.hset(key, "definition", json.dumps(parsed))
            if paused:
                await r.zrem(settings.redbeat_schedule_key, key)
            else:
                await r.zadd(settings.redbeat_schedule_key, {key: 0})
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
        """Score the entry 0, so Beat fires it at its next tick."""
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            if not await r.exists(key):
                return False
            await r.zadd(settings.redbeat_schedule_key, {key: 0})
        return True

    async def update(
        self,
        name: str,
        *,
        cadence: IntervalCadence | CrontabCadence | None,
        next_run_at_ts: float | None,
    ) -> bool:
        """Rewrite the definition's cadence and rescore the entry, as given.

        A new cadence without a next run keeps the entry's current score: Beat fires it then,
        and RedBeat computes each run after from the new cadence.
        """
        settings = celery_settings()
        key = settings.redbeat_task_key(name)
        async with _redbeat_redis() as r:
            definition = await r.hget(key, "definition")
            if not definition:
                return False
            if cadence is not None:
                parsed = json.loads(_text(definition))
                parsed["schedule"] = to_redbeat(cadence)
                await r.hset(key, "definition", json.dumps(parsed))
            if next_run_at_ts is not None:
                await r.zadd(settings.redbeat_schedule_key, {key: float(next_run_at_ts)})
        return True
